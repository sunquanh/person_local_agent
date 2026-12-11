/* 界面偏好的浏览器缓存键。按工作目录隔开，避免 A/B 串用。 */
'use strict';

/* 主题偏好：'system'（默认，跟随系统）| 'dark' | 'light'。
   纯函数：把偏好 + 系统深色与否解析成实际生效的 'dark' | 'light'。
   空值/非法值当 'system'，保证老缓存、旧 ui.json 都不断。 */
const THEME_PREFS = ['system', 'light', 'dark'];
function resolveThemePref(pref, systemDark) {
  if (pref === 'dark') return 'dark';
  if (pref === 'light') return 'light';
  return systemDark ? 'dark' : 'light';
}
function themePrefLabel(pref) {
  if (pref === 'dark') return '深色';
  if (pref === 'light') return '浅色';
  return '跟随系统';
}

function uiCacheKey(workspace, name) {
  return 'wb:' + encodeURIComponent(String(workspace || '')) + ':' + name;
}

function uiSaveMessage(ok) {
  return ok ? '' : '界面偏好未写入工作目录，仅在当前工作区临时生效';
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { uiCacheKey: uiCacheKey, uiSaveMessage: uiSaveMessage,
    THEME_PREFS: THEME_PREFS, resolveThemePref: resolveThemePref,
    themePrefLabel: themePrefLabel };
}
