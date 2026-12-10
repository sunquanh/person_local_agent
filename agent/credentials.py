# -*- coding: utf-8 -*-
"""跨机加密凭证（SOPS 思路：密文文件可拷贝/同步，口令只在人脑里）。

与既有 encrypt_key.py 的关系（先评估再复用）：
- encrypt_key.py 是**机器绑定**的：主密钥在 ~/.local_agent_v2.key，
  换机器解不开，除非把密钥文件/AGENT_KEY 一并带走——那等于把钥匙
  和锁放一起同步，跨机场景不成立。它继续负责 config 里的 ENC:
  形态（防配置文件被直接阅读），本模块不替代它。
- 本模块是**口令绑定**的：scrypt 从用户口令派生密钥，密文文件
  credentials.enc.json 可放进同步盘/仓库，新机器输口令解锁。

算法选型（诚实标注，不冒充）：
- 装有 cryptography 包时用 AES-256-GCM（标准 AEAD，首选）。
- 没有时用标准库构造：scrypt 派生 64 字节，前半作 HMAC-SHA256
  CTR 流加密密钥（复用 encrypt_key._xor_stream，同一套已在生产
  里保护 api_key 的构造）、后半作 MAC 密钥，encrypt-then-MAC，
  标签覆盖头部元数据+IV+密文，防篡改与算法降级。
  这是**非标准组合**：原语（scrypt/HMAC-SHA256）是标准的，组合
  方式未经第三方审计，不等同于 AES-GCM 的保证；它的定位是
  「离线机零依赖也能跨机」，强度下限与既有 ENC: 一致。介意者
  装 cryptography 后重新迁移即可升级为 AES-256-GCM（文件头会
  记录实际算法，解锁按文件头走，不会静默降级）。
- 威胁模型：防密文文件泄露后的离线爆破（靠 scrypt 成本+口令
  强度，口令太弱则无解）；不防本机已被攻陷（解锁后明文在进程
  内存里）、不防键盘记录。口令错误与密文被篡改不区分报错，
  避免给攻击者当预言机。
- 明文绝不写日志、绝不进模型上下文、接口响应只回键名不回值。
"""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path

from agent.logsetup import get

log = get('credentials')

# encrypt_key 在程序根目录（不在 agent 包内），与 httpd 里
# `from encrypt_key import ...` 同口径：根目录本就在 sys.path 里。
from encrypt_key import _xor_stream  # noqa: E402

VERSION = 1
_SCRYPT = {'n': 32768, 'r': 8, 'p': 1}
_SALT_LEN = 16
_IV_LEN = 16
_MIN_PASSPHRASE = 8


class CredentialsError(ValueError):
    pass


def cryptography_available() -> bool:
    try:
        import cryptography  # noqa: F401
        return True
    except Exception:
        return False


# KDF 参数封顶（按总内存/总工作量，不只看单参数）：正常文件
# n=32768,r=8,p=1 用 128*n*r=32MiB、工作量 n*r*p=262144。
# 上限留 4 倍内存 / 8 倍工作量的升级余量（如 n=131072,r=8,p=1
# 或 n=65536,r=8,p=2 都能过），再高就是恶意文件拿解锁当 DoS。
_MAX_KDF_MEM = 128 * 1024 * 1024        # 128*n*r 的上限（字节）
_MAX_KDF_WORK = 8 * 32768 * 8           # n*r*p 的上限


def _derive(passphrase: str, salt: bytes, params: dict) -> bytes:
    try:
        return hashlib.scrypt(
            str(passphrase).encode('utf-8'), salt=salt,
            n=int(params['n']), r=int(params['r']), p=int(params['p']),
            dklen=64, maxmem=256 * 1024 * 1024)
    except (ValueError, MemoryError, OverflowError) as e:
        # 参数越界/maxmem 不足时 OpenSSL 抛裸 ValueError：统一转
        # CredentialsError，接口层按 400 处理，不漏 500+traceback。
        raise CredentialsError('凭证文件 KDF 参数异常，已拒绝') from e


def _header_bytes(doc: dict) -> bytes:
    """被认证的头部：版本/KDF 参数/盐/算法名，防篡改参数与降级。"""
    head = {'version': doc['version'], 'kdf': doc['kdf'],
            'cipher': doc['cipher']['name']}
    return json.dumps(head, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


def encrypt_credentials(values: dict, passphrase: str) -> dict:
    """dict[str,str] -> 可落盘的密文文档（dict）。"""
    if len(str(passphrase or '')) < _MIN_PASSPHRASE:
        raise CredentialsError(
            '口令至少 %d 个字符（太短的口令 scrypt 也救不了）'
            % _MIN_PASSPHRASE)
    plain = json.dumps({str(k): str(v) for k, v in (values or {}).items()},
                       ensure_ascii=False).encode('utf-8')
    salt = os.urandom(_SALT_LEN)
    iv = os.urandom(_IV_LEN)
    dk = _derive(passphrase, salt, _SCRYPT)
    use_aes = cryptography_available()
    doc = {
        'version': VERSION,
        'kdf': dict(_SCRYPT, name='scrypt',
                    salt=base64.b64encode(salt).decode('ascii')),
        'cipher': {'name': 'aes-256-gcm' if use_aes
                   else 'hmac-sha256-ctr-etm',
                   'iv': base64.b64encode(iv).decode('ascii')},
    }
    if use_aes:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        ct = AESGCM(dk[:32]).encrypt(iv, plain, _header_bytes(doc))
        doc['ciphertext'] = base64.b64encode(ct).decode('ascii')
    else:
        ct = _xor_stream(plain, dk[:32], iv)
        tag = hmac.new(dk[32:], _header_bytes(doc) + iv + ct,
                       hashlib.sha256).digest()
        doc['ciphertext'] = base64.b64encode(ct).decode('ascii')
        doc['tag'] = base64.b64encode(tag).decode('ascii')
    return doc


def decrypt_credentials(doc: dict, passphrase: str) -> dict:
    """密文文档 -> dict[str,str]。口令错/被篡改统一抛 CredentialsError。"""
    try:
        if not isinstance(doc, dict) or doc.get('version') != VERSION:
            raise CredentialsError('无法识别的凭证文件格式')
        kdf = doc['kdf']
        if kdf.get('name') != 'scrypt':
            raise CredentialsError('无法识别的 KDF')
        # 参数上限：防恶意文件把解锁变成 DoS。单参数范围之外再按
        # 总内存（128*n*r）与总工作量（n*r*p）封顶——只卡单参数
        # 时 n=2^20,r=32,p=16 能把成本放大到正常的几千倍。
        n, r, p = int(kdf['n']), int(kdf['r']), int(kdf['p'])
        if not (1024 <= n <= 2 ** 20 and n & (n - 1) == 0
                and 1 <= r <= 32 and 1 <= p <= 16
                and 128 * n * r <= _MAX_KDF_MEM
                and n * r * p <= _MAX_KDF_WORK):
            raise CredentialsError('凭证文件 KDF 参数异常，已拒绝')
        salt = base64.b64decode(kdf['salt'])
        iv = base64.b64decode(doc['cipher']['iv'])
        if not (8 <= len(salt) <= 64 and 12 <= len(iv) <= 32):
            raise CredentialsError('凭证文件损坏或格式不对')
        ct = base64.b64decode(doc['ciphertext'])
        name = doc['cipher']['name']
    except CredentialsError:
        raise
    except Exception:
        raise CredentialsError('凭证文件损坏或格式不对')
    dk = _derive(passphrase, salt, {'n': n, 'r': r, 'p': p})
    try:
        if name == 'aes-256-gcm':
            if not cryptography_available():
                raise CredentialsError(
                    '该凭证文件用 AES-256-GCM 加密，本机未装 cryptography '
                    '包，无法解锁（pip install cryptography 后重试）')
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            plain = AESGCM(dk[:32]).decrypt(iv, ct, _header_bytes(doc))
        elif name == 'hmac-sha256-ctr-etm':
            tag = base64.b64decode(doc.get('tag') or '')
            expect = hmac.new(dk[32:], _header_bytes(doc) + iv + ct,
                              hashlib.sha256).digest()
            if not hmac.compare_digest(expect, tag):
                raise CredentialsError('口令错误或凭证文件被篡改')
            plain = _xor_stream(ct, dk[:32], iv)
        else:
            raise CredentialsError('无法识别的加密算法: %s' % name)
        values = json.loads(plain.decode('utf-8'))
    except CredentialsError:
        raise
    except Exception:
        raise CredentialsError('口令错误或凭证文件被篡改')
    if not isinstance(values, dict):
        raise CredentialsError('凭证文件内容格式不对')
    return {str(k): str(v) for k, v in values.items()}


def save_credentials(path, values: dict, passphrase: str) -> dict:
    """加密并原子落盘（0600）。返回文档元信息（不含明文）。"""
    doc = encrypt_credentials(values, passphrase)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + '.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        os.replace(str(tmp), str(p))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    log.info('加密凭证已保存: %s（%d 项，算法 %s）',
             p, len(values or {}), doc['cipher']['name'])
    return {'algorithm': doc['cipher']['name'], 'keys': sorted(values or {})}


def load_credentials(path, passphrase: str) -> dict:
    p = Path(path)
    if not p.is_file():
        raise CredentialsError('凭证文件不存在: %s' % p)
    try:
        doc = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise CredentialsError('凭证文件无法读取或不是 JSON')
    return decrypt_credentials(doc, passphrase)


def credentials_meta(path) -> dict:
    """不解锁也能看的元信息：存在与否、算法（不含键名/值）。"""
    p = Path(path)
    if not p.is_file():
        return {'exists': False, 'algorithm': '', 'path': str(p)}
    algorithm = ''
    try:
        doc = json.loads(p.read_text(encoding='utf-8'))
        algorithm = str((doc.get('cipher') or {}).get('name') or '')
    except Exception:
        algorithm = '无法识别'
    return {'exists': True, 'algorithm': algorithm, 'path': str(p)}
