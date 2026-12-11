'use strict';

/* ── 工作台任务中心（左栏）：跨会话任务列表 ────────────────────
   数据源只有 /api/jobs 一处（04-panels.js 的 checkRunBanner 每 5 秒
   轮询、空闲约 30 秒一轮，本文件不另起轮询，只接它的回包）。
   批量作业与对话运行两类任务：运行中置顶 + 圆点；点批量作业打开
   批量弹窗并展开该作业，点对话运行跳到对应会话。
   纯函数（wb*）不碰 DOM，node 可直接 require 测（见 tests/test_workbench.py）。 */

const WB_STATUS = {
  running: '运行中', paused: '已暂停', done: '已完成', canceled: '已取消',
  failed: '失败', error: '失败', stopped: '已停止', interrupted: '已中断',
  uncertain: '结果不确定', queued: '排队中', stopping: '停止中',
};
function wbStatusText(kind, status) {
  if (status && WB_STATUS[status]) return WB_STATUS[status];
  if (status) return status;
  return kind === 'batch' ? '批量作业' : '对话';
}
function wbStClass(status) {
  if (status === 'running') return 'run';
  if (status === 'done') return 'done';
  if (status === 'failed' || status === 'error') return 'err';
  return 'mut';
}
/* 批量作业进度：counts 缺失时当 0，不抛错 */
function wbBatchCounts(j) {
  const c = (j && j.counts) || {};
  return {
    done: Number(c.done) || 0,
    failed: Number(c.failed) || 0,
    total: Number(j && j.total) || 0,
  };
}
/* 可排序时间戳：批量 created_at 是 'YYYY-MM-DD HH:MM:SS' 字符串，
   对话 started_at 是 epoch 秒；都归一成 epoch 秒，解析失败当 0 */
function wbTimeEpoch(v) {
  if (typeof v === 'number' && isFinite(v)) return v;
  if (typeof v === 'string' && v) {
    const t = Date.parse(v.replace(' ', 'T'));
    return isNaN(t) ? 0 : Math.floor(t / 1000);
  }
  return 0;
}
/* 短时间：'12-11 10:30'；非法值返回 '' */
function wbTimeLabel(v) {
  if (typeof v === 'number' && v > 0) {
    const d = new Date(v * 1000);
    if (isNaN(d.getTime())) return '';
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  if (typeof v === 'string' && v.length >= 16) return v.slice(5, 16);
  return '';
}
function wbSessionTitle(sid, sessions) {
  const list = sessions
    || (typeof state !== 'undefined' ? (state.sessions || []) : []);
  const s = (list || []).find((x) => x && x.id === sid);
  if (s && s.title) return s.title;
  return sid ? ('会话 ' + String(sid).slice(0, 6)) : '未关联会话';
}
/* 把 /api/jobs 回包归一成任务列表（批量 + 对话运行） */
function wbCollectTasks(d, sessions) {
  const out = [];
  const batch = (d && Array.isArray(d.batch)) ? d.batch : [];
  for (const j of batch) {
    if (!j || typeof j !== 'object') continue;
    const c = wbBatchCounts(j);
    out.push({
      kind: 'batch', id: j.id || '', sid: j.sid || '',
      name: j.name || '批量作业', status: j.status || '',
      done: c.done, failed: c.failed, total: c.total,
      ts: wbTimeEpoch(j.created_at), label: j.created_at || '',
    });
  }
  const runs = (d && Array.isArray(d.runs)) ? d.runs : [];
  for (const r of runs) {
    if (!r || typeof r !== 'object') continue;
    out.push({
      kind: 'run', id: r.id || '', sid: r.sid || '',
      name: wbSessionTitle(r.sid, sessions) || '对话任务',
      status: r.status || '', done: 0, failed: 0, total: 0,
      ts: wbTimeEpoch(r.started_at), label: r.started_at || 0,
    });
  }
  return out;
}
/* 左栏状态分组（Orca 思路）：运行中 / 已完成 / 闲置。
   运行中：running、queued、stopping；已完成：done；其余进闲置。
   空组不返回；组内沿用 wbSortTasks 的顺序（运行中置顶 + 时间倒序）。 */
const WB_GROUPS = [
  { key: 'running', label: '运行中' },
  { key: 'done', label: '已完成' },
  { key: 'idle', label: '闲置' },
];
function wbGroupOf(it) {
  if (!it) return 'idle';
  if (it.status === 'running' || it.status === 'queued' || it.status === 'stopping') return 'running';
  if (it.status === 'done') return 'done';
  return 'idle';
}
function wbGroupTasks(items) {
  const sorted = wbSortTasks(items);
  const groups = WB_GROUPS.map((g) => ({ key: g.key, label: g.label, items: [] }));
  for (const it of sorted) {
    groups.find((g) => g.key === wbGroupOf(it)).items.push(it);
  }
  return groups.filter((g) => g.items.length);
}
/* 运行中置顶，其余按时间倒序 */
function wbSortTasks(items) {
  return (items || []).slice().sort((a, b) => {
    const ar = a.status === 'running' ? 0 : 1;
    const br = b.status === 'running' ? 0 : 1;
    if (ar !== br) return ar - br;
    return (b.ts || 0) - (a.ts || 0);
  });
}
/* 会话列表「最近任务」一行小字（纯文本，调用方 esc 后再拼 HTML）：
   有批量作业优先显示批量进度，否则显示最近一次对话运行状态 */
function wbSessionLineFor(sid, d) {
  if (!sid || !d || typeof d !== 'object') return '';
  const bj = (d.by_session && d.by_session[sid]) || null;
  if (bj) {
    const c = wbBatchCounts(bj);
    const fail = c.failed ? `（${c.failed} 失败）` : '';
    return `批量：${c.done}/${c.total} ${wbStatusText('batch', bj.status)}${fail}`;
  }
  const runs = Array.isArray(d.runs) ? d.runs : [];
  const r = runs.find((x) => x && x.sid === sid);
  if (!r) return '';
  return `对话：${wbStatusText('run', r.status)}`;
}
function wbItemHtml(it, sessions) {
  const running = it.status === 'running';
  const st = wbStatusText(it.kind, it.status);
  const sess = wbSessionTitle(it.sid, sessions);
  const prog = it.kind === 'batch' && it.total
    ? `${it.done}/${it.total}` + (it.failed ? ` · ${it.failed} 失败` : '') : '';
  const pct = it.kind === 'batch' && it.total
    ? Math.max(0, Math.min(100, Math.round((it.done / it.total) * 100))) : 0;
  const meta = [it.kind === 'batch' ? '批量' : '对话', sess, prog,
    wbTimeLabel(it.label)].filter(Boolean).join(' · ');
  return `<button type="button" class="wb-item${running ? ' running' : ''}" ` +
    `data-kind="${esc(it.kind)}" data-id="${esc(it.id)}" data-sid="${esc(it.sid)}" ` +
    `title="${esc(it.name)}">` +
    `<span class="wb-dot wb-dot-${wbStClass(it.status)}${running ? ' run-dot' : ''}" title="${esc(st)}"></span>` +
    `<span class="wb-main"><span class="wb-name">${esc(it.name)}</span>` +
    `<span class="wb-meta">${esc(meta)}</span></span>` +
    `<span class="wb-st wb-st-${wbStClass(it.status)}">${esc(st)}</span>` +
    (it.kind === 'batch' && it.total
      ? `<span class="wb-bar"><i style="width:${pct}%"></i></span>` : '') +
    `</button>`;
}

/* ── 渲染（接 checkRunBanner 的回包，不另起轮询）────────────── */
let wbJobs = null;       // 最近一次 /api/jobs 回包
let wbLinesKey = '';     // 会话「最近任务」行派生值，上次渲染时的快照
function wbSessionLine(sid) {
  return wbJobs ? wbSessionLineFor(sid, wbJobs) : '';
}
function renderWorkbench(d) {
  if (!d || typeof d !== 'object') return;
  wbJobs = d;
  const sessions = (typeof state !== 'undefined' ? (state.sessions || []) : []);
  const box = $('#wbList');
  if (box) {
    const items = wbSortTasks(wbCollectTasks(d, sessions));
    const groups = wbGroupTasks(items);
    let shown = 0;
    let html = '';
    for (const g of groups) {
      const rest = 20 - shown;
      if (rest <= 0) break;
      const slice = g.items.slice(0, rest);
      shown += slice.length;
      html += `<div class="wb-group-label">${esc(g.label)} · ${g.items.length}</div>` +
        slice.map((it) => wbItemHtml(it, sessions)).join('');
    }
    box.innerHTML = shown
      ? html + (items.length > shown
          ? `<div class="muted wb-more">共 ${items.length} 个任务，仅显示最新 ${shown} 个</div>` : '')
      : '<div class="muted wb-empty">暂无任务</div>';
  }
  const cnt = $('#wbCount');
  if (cnt) {
    const n = ((d.runs || []).filter((r) => r.status === 'running').length) +
      ((d.batch || []).filter((j) => j.status === 'running').length);
    cnt.textContent = n ? `${n} 运行中` : '';
  }
  // 会话「最近任务」行：派生值变了才重绘会话列表，避免每 5 秒整列闪烁
  const lines = {};
  sessions.forEach((s) => {
    const line = wbSessionLineFor(s.id, d);
    if (line) lines[s.id] = line;
  });
  const key = JSON.stringify(lines);
  if (key !== wbLinesKey) {
    wbLinesKey = key;
    if (typeof renderSessions === 'function') renderSessions();
  }
}
function wbOpenBatch(id) {
  // 先把作业记成展开态再开弹窗：弹窗里的 renderBatchList 会直接展开它
  try {
    if (typeof batchState !== 'undefined' && batchState.expanded && id) {
      batchState.expanded.add(id);
    }
  } catch (e) {}
  if (typeof openBatch === 'function') openBatch();
}

/* ── 初始化（只在浏览器里跑；node require 时跳过）──────────── */
if (typeof document !== 'undefined' && document.querySelector) {
  const wbSec = document.querySelector('#wbTasks');
  const wbToggle = document.querySelector('#btnWbToggle');
  if (wbToggle && wbSec) {
    wbToggle.addEventListener('click', () => {
      const collapsed = wbSec.classList.toggle('wb-collapsed');
      wbToggle.textContent = collapsed ? '展开' : '收起';
      wbToggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    });
  }
  const wbList = document.querySelector('#wbList');
  if (wbList) {
    wbList.addEventListener('click', (e) => {
      const b = e.target.closest('.wb-item');
      if (!b) return;
      if (b.dataset.kind === 'batch') wbOpenBatch(b.dataset.id);
      else if (b.dataset.sid && typeof selectSession === 'function') {
        selectSession(b.dataset.sid);
      }
    });
  }
  // 首屏就拉一次任务中心，不等 5 秒后的第一轮轮询
  if (typeof checkRunBanner === 'function') checkRunBanner();
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    wbBatchCounts, wbCollectTasks, wbSortTasks, wbStatusText,
    wbTimeEpoch, wbTimeLabel, wbSessionLineFor, wbSessionTitle,
    wbItemHtml, renderWorkbench, wbSessionLine,
    wbGroupTasks, wbGroupOf, WB_GROUPS,
  };
}
