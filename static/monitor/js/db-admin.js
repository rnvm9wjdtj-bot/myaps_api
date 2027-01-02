/**
 * db-admin.js — 主账套数据管理页逻辑
 * 依赖：dbadmin-auth.js (DbAdminAuth), tabulator.min.js (Tabulator)
 *
 * 布局：左栏表列表；右栏表数据 + 该表的预设动作按钮（动态）
 * 鉴权：独立于 OM，账号取自 peg_main.t_user，token 存 localStorage（15 天长效）
 */

// ===== 全局状态 =====
var allActions = [];             // 全部预设动作（从后端拉取）
var allTables = [];              // 全部表名缓存
var currentAction = null;        // 当前选中的动作
var pendingKeys = [];            // batch_update dry-run 返回的候选键值集合（确认写入时回传）
var querySelectedRows = {};      // {actionId: Set<rowKey>} 记录勾选行（以业务键组合为标识，跨数据重载稳定）
var tableBusinessKeys = {};      // {tableName: [业务键列名]}，boot 时从后端拉取
var queryFilters = {};           // {actionId: {字段名: 输入值}} 当前后端 filter 条件（点 🔍 / 回车后随请求下发）

// 行的业务键组合标识（JSON 序列化；数据重载后键不变的行保持勾选，行号仅用于显示）
function rowKey(actionId, row) {
    var action = null;
    for (var i = 0; i < allActions.length; i++) {
        if (allActions[i].id === actionId) { action = allActions[i]; break; }
    }
    var keys = (action && tableBusinessKeys[action.table]) || [];
    return JSON.stringify(keys.map(function (k) { return row[k]; }));
}

// row_when 三层结构：groups = [group, ...]，group = [condition, ...]，condition = [col, op, val]
// 语义：group 间 OR（任一组满足即可），group 内 AND（全部满足）
// op 支持：=、!=、>、>=、<、<=、in、like（后端启动校验同口径白名单）
// 注意：> >= < <= 按 Number 比较，非数值（如日期串）NaN 恒 false，不适用于日期条件
function matchRowWhen(row, groups) {
    if (!groups || !groups.length) return true;
    return groups.some(function (conditions) {
        if (!conditions || !conditions.length) return false;
        return conditions.every(function (c) {
            var col = c[0], op = c[1], val = c[2];
            var v = row[col];
            if (v === undefined || v === null) v = '';
            switch (op) {
                case '=':  return String(v) == String(val);
                case '!=': return String(v) != String(val);
                case '>':  return Number(v) > Number(val);
                case '>=': return Number(v) >= Number(val);
                case '<':  return Number(v) < Number(val);
                case '<=': return Number(v) <= Number(val);
                case 'in': return Array.isArray(val) ? val.indexOf(v) >= 0 : false;
                case 'like': return String(v).indexOf(String(val)) >= 0;
                default: return false;  // fail-closed：row_when 是限制性条件，未知运算符不得静默放行（后端已拦，此为纵深）
            }
        });
    });
}

// 勾选/取消勾选单行
function toggleQueryRowSelect(actionId, key, checked) {
    if (!actionId || !key) return;
    if (!querySelectedRows[actionId]) querySelectedRows[actionId] = new Set();
    if (checked) {
        querySelectedRows[actionId].add(key);
    } else {
        querySelectedRows[actionId].delete(key);
    }
}

// 全选/取消全选（仅对当前页生效，后端分页模式下缓存只有当前页行）
function toggleQuerySelectAll(actionId, checked) {
    if (!querySelectedRows[actionId]) querySelectedRows[actionId] = new Set();
    var cached = queryTabCache[actionId];
    if (checked) {
        if (cached && cached.data && cached.data.rows) {
            cached.data.rows.forEach(function (row) {
                querySelectedRows[actionId].add(rowKey(actionId, row));
            });
        }
    } else {
        var cachedRows = (cached && cached.data && cached.data.rows) || [];
        cachedRows.forEach(function (row) {
            querySelectedRows[actionId].delete(rowKey(actionId, row));
        });
    }
    // 重渲染当前 pane，checkbox 状态由 formatter 从 Set 恢复
    if (cached && cached.data) renderQueryPane(actionId, cached.data);
}

// ===== filter-bar：输入后点 🔍 按钮触发后端查询 =====
function onQueryFilterInput(actionId) {
    // 只收集输入值，不立即触发（等用户点 🔍 按钮）
    var pane = document.getElementById('pane-query-' + actionId);
    if (!pane) return;
    if (!queryFilters[actionId]) queryFilters[actionId] = {};
    pane.querySelectorAll('.query-filter-input').forEach(function (inp) {
        var v = inp.value.trim();
        if (v) queryFilters[actionId][inp.dataset.field] = v;
        else delete queryFilters[actionId][inp.dataset.field];
    });
}

// 🔍 按钮/回车：触发后端 filter 查询，重置到第 1 页
function applyQueryFilterInputs(actionId) {
    onQueryFilterInput(actionId);
    var state = queryPageState[actionId];
    if (state) state.page = 1;
    loadQueryAction(actionId);
}

// ===== 表数据页签的后端 filter-bar（全表上万行，filter 走后端 WHERE） =====
// 仅当后端下发的 filterable_columns 变化时才重建输入框，避免翻页/重查时清空用户输入
function renderTableFilterBar(filterableCols) {
    var bar = document.getElementById('table-filter-bar');
    currentTableFilterable = currentTableFilterable || [];
    // 列清单没变且 bar 已渲染过，跳过重建（输入过程中翻页不打断输入）
    var sig = (filterableCols || []).join(',');
    if (sig === currentTableFilterable.join(',') && bar.children.length > 0) return;
    currentTableFilterable = filterableCols || [];
    bar.innerHTML = '';
    if (!currentTableFilterable.length) {
        bar.style.display = 'none';
        return;
    }
    bar.style.display = 'flex';
    currentTableFilterable.forEach(function (f) {
        var span = document.createElement('span');
        span.style.cssText = 'font-size:11px; color:#6b7280;';
        span.textContent = f;
        var inp = document.createElement('input');
        inp.type = 'text';
        inp.dataset.field = f;
        inp.placeholder = '筛选';
        inp.style.cssText = 'font-size:12px; padding:2px 6px; width:110px;';
        // 恢复当前已有的过滤值（切表时已清空，跨页重查时保留）
        if (currentTableFilters[f]) inp.value = currentTableFilters[f];
        // 表数据是全表（可能上万行），COUNT+LIKE 代价高：不做输入即查，
        // 仅在回车或点「查询」按钮后显式触发
        inp.onkeydown = function (e) { if (e.key === 'Enter') applyTableFilterInputs(); };
        bar.appendChild(span);
        bar.appendChild(inp);
    });
    var btn = document.createElement('button');
    btn.className = 'btn btn-primary';
    btn.style.cssText = 'font-size:12px; padding:2px 10px;';
    btn.textContent = '🔍 查询';
    btn.onclick = function () { applyTableFilterInputs(); };
    bar.appendChild(btn);
}

// 表数据页签「查询」按钮/回车：收集全部 filter 输入当前值 → 重置到第 1 页 → 带 filters 重新请求后端
function applyTableFilterInputs() {
    var bar = document.getElementById('table-filter-bar');
    if (!bar) return;
    bar.querySelectorAll('input').forEach(function (inp) {
        var v = inp.value.trim();
        if (v) currentTableFilters[inp.dataset.field] = v;
        else delete currentTableFilters[inp.dataset.field];
    });
    currentBrowsePage = 1;   // 过滤后行数变了，回到第 1 页
    loadTableRows(0);        // 显式触发查询（不强制最小 loading）
}
var actionTable = null;          // 动作结果 Tabulator
var tableBrowseTable = null;     // 表浏览 Tabulator
var currentBrowseTable = null;   // 当前浏览的表名
var currentBrowsePage = 1;
var currentBrowsePageSize = 100;
var currentBrowseTotal = 0;
// 表数据加载请求序号：新旧请求并发（连点查询/快速翻页）时，旧响应后到会覆盖新结果，以序号丢弃过期响应
var _tableRowsReqSeq = 0;
// 表数据页签的后端 filter（全表上万行，走后端 WHERE，非前端缓存）
var currentTableFilters = {};        // {列名: 输入值} 当前表的过滤条件
var currentTableFilterable = [];      // 当前表允许过滤的列（后端下发）
// query 页签请求序号：新旧请求并发时丢弃过期响应
var _queryReqSeq = {};
// 动态生成的 query Tabulator 实例集合
var queryTabulators = {};
// 当前激活的 query 页签 id（action 从哪个 query pane 发起）
var currentQueryActionId = null;
// 表数据页签数据是否已过期（批量写库后置 true，切回表数据页签时刷新）
var tableDataStale = false;

// ===== 初始化 =====
document.addEventListener('DOMContentLoaded', function () {
    if (!DbAdminAuth.getToken()) {
        DbAdminAuth.showLogin();   // 内部会加 body.logging-in 隐藏 .container，背景干净
        return;
    }
    renderDbAdminUserBadge();   // 页面刷新后恢复登录状态 badge
    boot();
});

async function doLogin() {
    await DbAdminAuth.doLogin(function () {
        // hideLogin 已移除 logging-in 并收起遮罩
        renderDbAdminUserBadge();
        boot();
    });
}

// 渲染导航栏 db-admin 登录状态 badge
function renderDbAdminUserBadge() {
    var badge = document.getElementById('dbadmin-user-badge');
    if (!badge) return;
    var token = DbAdminAuth.getToken();
    if (!token) {
        badge.style.display = 'none';
        return;
    }
    var user = DbAdminAuth.getUser() || '--';
    var expiresAt = DbAdminAuth.getExpiresAt();
    badge.style.display = '';
    document.getElementById('dbadmin-username').textContent = user;
    if (expiresAt > 0) {
        var remainSec = expiresAt - Math.floor(Date.now() / 1000);
        var remainDays = Math.max(0, Math.ceil(remainSec / 86400));
        document.getElementById('dbadmin-token-days').textContent = '· 剩 ' + remainDays + ' 天';
    } else {
        document.getElementById('dbadmin-token-days').textContent = '';
    }
}

// 登出：调后端销毁 session，清本地 token，跳转回监控首页
async function dbAdminLogout() {
    if (!confirm('确定登出 db-admin 账号？')) return;
    try {
        await DbAdminAuth.fetch('/monitor/api/db-admin/auth/logout', { method: 'POST' });
    } catch (e) {
        // 即使后端调用失败（如网络断），也要清本地 token
    }
    DbAdminAuth.clearToken();
    // 跳回监控首页（匿名只读态）
    window.location.href = '/monitor';
}

// ===== 响应检查：非 2xx 时取 detail 抛错（401 已由 DbAdminAuth.fetch 拦截） =====
async function ensureOk(resp) {
    if (resp.ok) return;
    var msg = 'HTTP ' + resp.status;
    try {
        var d = await resp.json();
        if (d.detail) msg = d.detail;
    } catch (e) { /* 无 JSON 体则保留 HTTP 状态码提示 */ }
    throw new Error(msg);
}

// ===== 启动 =====
async function boot() {
    try {
        var [actionResp, tableResp] = await Promise.all([
            DbAdminAuth.fetch('/monitor/api/db-admin/actions'),
            DbAdminAuth.fetch('/monitor/api/db-admin/tables')
        ]);
        await ensureOk(actionResp);
        await ensureOk(tableResp);
        var actionData = await actionResp.json();
        var tableData = await tableResp.json();

        document.getElementById('main-db-badge').textContent = '账套：' + actionData.main_db;
        allActions = actionData.actions || [];
        tableBusinessKeys = actionData.table_keys || {};
        allTables = tableData.tables || [];
        renderTableList(allTables);

        document.getElementById('table-filter').addEventListener('input', function (e) {
            var kw = e.target.value.trim().toLowerCase();
            renderTableList(allTables.filter(function (t) {
                return !kw || t.name.toLowerCase().includes(kw) || t.label.toLowerCase().includes(kw);
            }));
        });
    } catch (e) {
        if (e.code === 'unauthorized') {
            DbAdminAuth.showLogin();
            return;
        }
        alert('加载失败：' + e.message);
    }
}

// ===== 表列表（顶部横向导航栏） =====
function renderTableList(tables) {
    var container = document.getElementById('table-list');
    container.innerHTML = '';
    tables.forEach(function (t) {
        var div = document.createElement('div');
        div.className = 'action-item';
        div.dataset.name = t.name;
        div.title = t.name;   // 鼠标悬停显示数据库表名
        // 表有预设动作时加个小标记
        var hasAction = allActions.some(function (a) { return a.table === t.name; });
        // 显示中文 label，数据库表名放 tooltip
        div.innerHTML = (t.label || t.name) + (hasAction ? ' <span style="color:#f59e0b;font-size:11px;">⚡</span>' : '');
        div.onclick = function () { browseTable(t.name, div); };
        container.appendChild(div);
    });
}

// ===== 表浏览 + 动作按钮 =====
async function browseTable(tableName, el) {
    document.querySelectorAll('#table-list .action-item').forEach(function (n) { n.classList.remove('active'); });
    if (el) el.classList.add('active');

    currentBrowseTable = tableName;
    currentBrowsePage = 1;
    // 切表清空表数据页签的后端 filter 与 filter-bar 输入
    currentTableFilters = {};
    currentTableFilterable = [];
    document.getElementById('table-filter-bar').innerHTML = '';
    document.getElementById('table-filter-bar').style.display = 'none';

    document.getElementById('table-detail-card').style.display = 'flex';
    document.getElementById('action-modal-overlay').style.display = 'none';
    // 切回表数据视图
    switchViewTab('table');

    // 清空 query 页签缓存和动态 DOM
    clearQueryTabs();

    // 生成 query 类页签（懒加载）
    renderActionTabs(tableName);

    await loadTableRows();
}

// ===== 生成 query 类页签（懒加载） =====
function renderActionTabs(tableName) {
    var tabContainer = document.getElementById('tab-query-container');
    var paneContainer = document.getElementById('pane-query-container');
    tabContainer.innerHTML = '';
    paneContainer.innerHTML = '';

    var queryActions = allActions.filter(function (a) { return a.table === tableName && a.kind === 'query'; });

    queryActions.forEach(function (a) {
        // 页签按钮
        var btn = document.createElement('button');
        btn.className = 'view-tab';
        btn.id = 'tab-query-' + a.id;
        // query 图标可配：a.icon（默认 🔍）
        var qIcon = a.icon || '🔍';
        btn.textContent = qIcon + ' ' + a.label;
        if (a.description) btn.title = a.description;
        btn.onclick = function () { switchViewTab('query:' + a.id); };
        tabContainer.appendChild(btn);

        // 对应 pane（初始隐藏），顶部预留 action-bar 位置
        // table 区域预放 loading 占位，pane 一切换就自动显示（不依赖 JS 时序）
        var pane = document.createElement('div');
        pane.id = 'pane-query-' + a.id;
        pane.style.cssText = 'display:none; flex-direction:column; flex:1; min-height:0; overflow:hidden;';
        // filter-bar：query 配置了 filterable 字段时，在 toolbar 渲染「字段名 + 输入框 + 🔍 查询按钮」
        // 后端 filter（不重新查库），输入后点 🔍 按钮或回车触发
        var filterBarHtml = '';
        if (a.filterable && a.filterable.length) {
            filterBarHtml = '<div class="query-filter-bar" style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">';
            a.filterable.forEach(function (f) {
                filterBarHtml +=
                    '<span style="font-size:11px; color:#6b7280;">' + f + '</span>' +
                    '<input type="text" class="query-filter-input" data-field="' + f +
                    '" data-action-id="' + a.id + '" placeholder="筛选" ' +
                    'style="font-size:12px; padding:2px 6px; width:110px;" ' +
                    'oninput="onQueryFilterInput(\'' + a.id + '\')" ' +
                    'onkeydown="if(event.key===\'Enter\')applyQueryFilterInputs(\'' + a.id + '\')">';
            });
            filterBarHtml +=
                '<button class="btn btn-primary" style="font-size:12px; padding:2px 10px;" ' +
                'onclick="applyQueryFilterInputs(\'' + a.id + '\')">🔍 查询</button>' +
                '</div>';
        }
        pane.innerHTML =
            '<div class="query-toolbar" style="display:flex; gap:8px; align-items:center; flex-shrink:0; margin-bottom:8px; flex-wrap:wrap;">' +
            filterBarHtml +
            '  <div class="query-message" style="flex:1;"></div>' +
            '</div>' +
            '<div class="query-table" style="flex:1; min-height:0;">' +
            '  <div class="query-loading" style="display:flex;align-items:center;justify-content:center;height:100%;min-height:300px;font-size:16px;color:#6b7280;">⏳ 正在查询数据…</div>' +
            '</div>';
        paneContainer.appendChild(pane);

        // 在该 query tab 按钮旁边渲染 for_query 含此 query id 的 batch_update 按钮
        renderQueryTabActions(a.id, tableName);
    });
}

// ===== query tab 按钮旁边的 action 按钮：激活时显示，非激活时隐藏 =====
function renderQueryTabActions(queryActionId, tableName) {
    var tabBtn = document.getElementById('tab-query-' + queryActionId);
    if (!tabBtn) return;

    var actions = allActions.filter(function (a) {
        return a.table === tableName && a.kind === 'batch_update' &&
               a.for_query && a.for_query.indexOf(queryActionId) >= 0 &&
               !a.row_only;   // row_only 的 action 只在行内显示，不在顶部批量按钮区出现
    });

    // 创建按钮容器（插在 tab 按钮后面，初始折叠）
    var container = document.createElement('span');
    container.className = 'tab-action-buttons';

    actions.forEach(function (a) {
        var btn = document.createElement('button');
        // 按钮样式可配：action.style = bootstrap 类名（默认 btn-primary），action.icon = 图标（默认 ⚡）
        // do: "DELETE" 强制 btn-danger（危险操作红色警示）
        var styleCls = (a.do === 'DELETE') ? 'btn-danger' : (a.style || 'btn-primary');
        var icon = a.icon || '⚡';
        btn.className = 'btn ' + styleCls;
        btn.style.cssText = 'font-size:12px; padding:2px 8px; margin:0;';
        btn.textContent = icon + ' ' + a.label;
        btn.title = a.do === 'DELETE'
            ? '勾选行后点击此按钮，将永久删除勾选行'
            : '勾选行后点击此按钮，仅对勾选行生效';
        btn.onclick = function (e) { e.stopPropagation(); openActionPanel(a); };
        container.appendChild(btn);
    });

    tabBtn.parentElement.insertBefore(container, tabBtn.nextSibling);
}

// ===== 清空 query 页签缓存和动态 DOM（切表时调用） =====
function clearQueryTabs() {
    Object.keys(queryTabulators).forEach(function (id) {
        if (queryTabulators[id]) { queryTabulators[id].destroy(); queryTabulators[id] = null; }
    });
    queryTabulators = {};
    queryTabCache = {};
    queryPageState = {};
    queryFilters = {};   // filter-bar 条件随切表清空
}

// ===== 视图 Tab 切换（支持 table / query:{actionId}） =====
function switchViewTab(tab) {
    var paneTable = document.getElementById('pane-table');
    var paneQueryContainer = document.getElementById('pane-query-container');
    var tabTable = document.getElementById('tab-pane-table');

    // 先全部隐藏
    paneTable.style.display = 'none';
    paneQueryContainer.style.display = 'none';
    tabTable.classList.remove('active');
    document.querySelectorAll('#tab-query-container .view-tab').forEach(function (n) { n.classList.remove('active'); });
    // 隐藏所有 action 按钮容器（移除 visible class 触发收起动画）
    document.querySelectorAll('.tab-action-buttons').forEach(function (c) { c.classList.remove('visible'); });

    if (tab === 'table') {
        paneTable.style.display = 'flex';
        tabTable.classList.add('active');
        currentQueryActionId = null;
        // 表数据 tab：更新翻页控件为后端分页状态
        var totalPages = Math.max(1, Math.ceil(currentBrowseTotal / currentBrowsePageSize));
        document.getElementById('table-page-info').textContent = '第 ' + currentBrowsePage + ' / ' + totalPages + ' 页';
        document.getElementById('table-meta').textContent = '共 ' + currentBrowseTotal + ' 行，第 ' + currentBrowsePage + '/' + totalPages + ' 页';
        // 数据过期（批量写库后）切回时重新加载
        if (tableDataStale) {
            tableDataStale = false;
            loadTableRows();
        }
    } else if (tab.startsWith('query:')) {
        var actionId = tab.slice(6);
        currentQueryActionId = actionId;
        paneQueryContainer.style.display = 'flex';
        // 隐藏所有 query pane，只显示当前的
        document.querySelectorAll('#pane-query-container > div').forEach(function (p) { p.style.display = 'none'; });
        var pane = document.getElementById('pane-query-' + actionId);
        if (pane) pane.style.display = 'flex';
        var tabBtn = document.getElementById('tab-query-' + actionId);
        if (tabBtn) tabBtn.classList.add('active');
        // 显示该 query tab 对应的 action 按钮（加 visible class 触发展开动画）
        var actionContainer = tabBtn ? tabBtn.nextElementSibling : null;
        if (actionContainer && actionContainer.classList.contains('tab-action-buttons')) {
            actionContainer.classList.add('visible');
        }

        // 表格区域已有居中「⏳ 正在查询数据…」提示，toolbar 不再重复显示
        var msgBox = pane ? pane.querySelector('.query-message') : null;

        // 懒加载：未加载时触发
        if (!queryTabCache[actionId] || !queryTabCache[actionId].loaded) {
            loadQueryAction(actionId);
        } else {
            // 已缓存：清掉旧消息
            if (msgBox) msgBox.innerHTML = '';
            // 已缓存：刷新翻页控件显示当前 query 的分页状态
            var cached = queryTabCache[actionId];
            var qState = queryPageState[actionId];
            if (cached.data && qState) {
                var qTotal = qState.total;
                var qTotalPages = Math.max(1, Math.ceil(qTotal / qState.pageSize));
                document.getElementById('table-page-info').textContent = '第 ' + qState.page + ' / ' + qTotalPages + ' 页';
                document.getElementById('table-meta').textContent = '共 ' + qTotal + ' 行，第 ' + qState.page + '/' + qTotalPages + ' 页';
            }
        }
    }
}

// ===== query 动作加载（请求驱动：后端分页 + 后端 filter） =====
async function loadQueryAction(actionId) {
    var state = queryPageState[actionId] || (queryPageState[actionId] = { page: 1, pageSize: 20, total: 0 });
    var seq = (_queryReqSeq[actionId] || 0) + 1;
    _queryReqSeq[actionId] = seq;

    var pane = document.getElementById('pane-query-' + actionId);
    var msgBox = pane ? pane.querySelector('.query-message') : null;
    var tableBox = pane ? pane.querySelector('.query-table') : null;

    // loading 提示
    if (tableBox) {
        tableBox.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;min-height:300px;font-size:16px;color:#6b7280;">⏳ 正在查询数据…</div>';
    }

    var startTime = Date.now();
    try {
        // 收集当前 filter 输入值
        var activeFilters = {};
        var filters = queryFilters[actionId] || {};
        Object.keys(filters).forEach(function (k) { if (filters[k]) activeFilters[k] = filters[k]; });

        var resp = await DbAdminAuth.fetch('/monitor/api/db-admin/actions/' + actionId + '/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                params: {},
                confirm: false,
                keys: [],
                page: state.page,
                filters: activeFilters
            })
        });
        await ensureOk(resp);
        var data = await resp.json();

        // 过期响应丢弃
        if (seq !== _queryReqSeq[actionId]) return;

        // 首次加载强制 loading 800ms，翻页/filter 触发不强制
        if (!queryTabCache[actionId] || !queryTabCache[actionId].loaded) {
            var elapsed = Date.now() - startTime;
            if (elapsed < 800) {
                await new Promise(function (r) { setTimeout(r, 800 - elapsed); });
            }
        }

        queryTabCache[actionId] = { loading: false, loaded: true, data: data };
        state.pageSize = data.page_size || state.pageSize;
        state.total = data.total || 0;
        // 同步后端钳位后的实际页码（越界请求被钳到末页时前端页码跟着修正）
        if (data.page) state.page = data.page;

        // 勾选不在这里做失效清理：后端分页下缓存只有当前页，清理会误删其他页的跨页勾选；
        // 写库成功后的勾选由 showResult 确认分支显式清空（后端本就按 keys 反查+逐行 rowcount 校验，陈旧勾选不会误写）

        renderQueryPane(actionId, data);
    } catch (e) {
        if (seq !== _queryReqSeq[actionId]) return;
        queryTabCache[actionId] = { loading: false, loaded: false };
        if (msgBox) msgBox.innerHTML = '<div class="result-message msg-error">查询失败：' + e.message + '</div>';
    }
}

// ===== 渲染 query 结果到对应 pane（后端分页，当前页直接渲染） =====
function renderQueryPane(actionId, data) {
    var pane = document.getElementById('pane-query-' + actionId);
    if (!pane) return;
    var msgBox = pane.querySelector('.query-message');
    var tableBox = pane.querySelector('.query-table');
    if (msgBox) msgBox.innerHTML = '';
    tableBox.innerHTML = '';

    var state = queryPageState[actionId];
    var total = data.total || 0;
    var totalPages = Math.max(1, Math.ceil(total / state.pageSize));

    // 分页模式下 total 是精确 COUNT，后端不再报截断；filter 生效时提示命中总数
    var filterActive = (queryFilters[actionId] && Object.keys(queryFilters[actionId]).length > 0);
    var filterNote = filterActive
        ? '<span class="result-message msg-info">过滤后命中 ' + total + ' 行</span>'
        : '';
    msgBox.innerHTML = filterNote
        ? '<div style="display:flex; flex-wrap:wrap; gap:12px; margin-bottom:8px;">' + filterNote + '</div>'
        : '';

    // 更新统一翻页控件
    document.getElementById('table-page-info').textContent = '第 ' + state.page + ' / ' + totalPages + ' 页';
    document.getElementById('table-meta').textContent = '共 ' + total + ' 行，第 ' + state.page + '/' + totalPages + ' 页';

    var rows = data.rows || [];

    if (rows.length > 0) {
        // 预计算行号（后端分页偏移）
        var pageOffset = (state.page - 1) * state.pageSize;
        rows.forEach(function (row, idx) {
            row._row_num = pageOffset + idx + 1;
        });

        if (queryTabulators[actionId]) { queryTabulators[actionId].destroy(); queryTabulators[actionId] = null; }

        var checkboxCol = {
            title: '<input type="checkbox" id="query-select-all-' + actionId +
                   '" title="全选/取消全选（仅对当前页生效）" onclick="toggleQuerySelectAll(\'' + actionId + '\', this.checked)">',
            field: '_selected',
            hozAlign: 'center',
            headerHozAlign: 'center',
            width: 40,
            sorter: false,
            headerSort: false,
            formatter: function (cell) {
                var row = cell.getRow().getData();
                var rk = rowKey(actionId, row);
                var isChecked = querySelectedRows[actionId] && querySelectedRows[actionId].has(rk);
                return '<input type="checkbox" class="query-row-checkbox" data-row-key="' + escHtml(rk) + '"' +
                    (isChecked ? ' checked' : '') + '>';
            },
            cellClick: function (e, cell) { e.stopPropagation(); },
        };

        var rowNumCol = {
            title: '<div style="font-weight:600;">#</div>',
            field: '_row_num',
            hozAlign: 'center',
            headerHozAlign: 'center',
            width: 70,
            sorter: false,
            headerSort: false,
            cellClick: function () {},
            cssClass: 'row-num-cell',
        };

        var columns = [checkboxCol, rowNumCol].concat(data.columns.map(function (c) {
            if (!c) return null;
            var name = typeof c === 'string' ? c : c.name;
            var title = typeof c === 'string' ? c : (c.title || name);
            var ftype = typeof c === 'string' ? '' : (c.type || '');
            if (!name) return null;
            var titleHtml = '<div style="font-weight:600;">' + title + '</div>' +
                            '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + name + '</div>' +
                            (ftype ? '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + ftype + '</div>' : '');
            return { title: titleHtml, field: name, hozAlign: 'center', headerHozAlign: 'center', maxWidth: 400, formatter: 'plaintext', variableHeight: true, cellClick: function () {} };
        }).filter(Boolean));

        // 末尾追加「操作」列：当前 query 关联的 row_only action 作为行内按钮，点击只对当前行生效
        // 表名从 query 配置自身取（非全局 currentBrowseTable），kind 口径与顶部批量区一致
        var qCfg = null;
        for (var qi = 0; qi < allActions.length; qi++) {
            if (allActions[qi].id === actionId) { qCfg = allActions[qi]; break; }
        }
        var rowActions = allActions.filter(function (a) {
            return qCfg && a.table === qCfg.table && a.kind === 'batch_update' &&
                   a.for_query && a.for_query.indexOf(actionId) >= 0 &&
                   a.row_only;   // 仅 row_only 的 action 在行内显示
        });
        if (rowActions.length > 0) {
            // 弹性占位列：吸收 fitDataStretch 的剩余空间，让操作列紧贴最右侧
            columns.push({
                title: '', field: '_row_spacer',
                widthGrow: 1, width: 200,   // 给足够大的初始宽度，避免 Tabulator 计算异常
                headerSort: false, sorter: false, resizable: false,
                cssClass: 'border-0',
            });
            // 根据按钮内容动态计算列宽
            var actionColWidth = rowActions.reduce(function (sum, a) {
                var label = a.label || a.id;
                var textW = label.length * 13 + 24;
                return sum + textW;
            }, 0) + 20;
            columns.push({
                title: '<div style="font-weight:600;">操作</div>',
                field: '_row_actions',
                hozAlign: 'center',
                headerHozAlign: 'center',
                width: actionColWidth,
                maxWidth: actionColWidth,
                widthGrow: 0,
                sorter: false,
                headerSort: false,
                frozen: true,
                formatter: function (cell) {
                    var row = cell.getRow().getData();
                    var rk = rowKey(actionId, row);
                    return rowActions.map(function (a) {
                        // row_when 逐行判断：不满足条件的行按钮显示但禁用
                        var enabled = !a.row_when || matchRowWhen(row, a.row_when);
                        var style = enabled ? (a.style || 'btn-primary') : 'btn-secondary';
                        if (a.do === 'DELETE' && enabled) style = 'btn-danger';
                        var icon = a.icon || '⚡';
                        var label = a.label || a.id;
                        var disabledAttr = enabled ? '' : 'disabled';
                        var disabledStyle = enabled ? '' : 'opacity:0.5; cursor:not-allowed;';
                        return '<button class="btn btn-sm ' + escHtml(style) + ' row-action-btn" ' +
                               'style="white-space:nowrap; font-size:11px; padding:3px 10px; margin:0 3px; display:inline-flex; align-items:center; gap:4px;' + disabledStyle + '" ' +
                               disabledAttr + ' ' +
                               'data-action-id="' + escHtml(a.id) + '" ' +
                               'data-row-key="' + escHtml(rk) + '" ' +
                               'title="' + escHtml(a.description || label) + '">' +
                               '<span style="font-size:12px;">' + escHtml(icon) + '</span>' +
                               '<span>' + escHtml(label) + '</span>' +
                               '</button>';
                    }).join('');
                },
                cellClick: function (e, cell) { e.stopPropagation(); },
            });
        }

        if (!tableBox._rowSelectBound) {
            tableBox._rowSelectBound = true;
            tableBox.addEventListener('click', function (e) {
                // 用 closest 向上找：行内按钮内含 icon/label 两个 span，点文字时 e.target 是子元素而非 button
                var cb = e.target.closest ? e.target.closest('.query-row-checkbox') : null;
                if (cb) {
                    e.stopPropagation();
                    toggleQueryRowSelect(actionId, cb.dataset.rowKey, cb.checked);
                    return;
                }
                var btn = e.target.closest ? e.target.closest('.row-action-btn') : null;
                if (btn && !btn.disabled) {
                    e.stopPropagation();
                    runRowAction(btn.dataset.actionId, btn.dataset.rowKey);
                }
            });
        }

        requestAnimationFrame(function () {
            var containerH = tableBox.offsetHeight;
            if (!containerH || containerH < 100) containerH = 500;
            queryTabulators[actionId] = new Tabulator(tableBox, {
                data: rows,
                columns: columns,
                layout: 'fitDataStretch',
                height: containerH,
                placeholder: '暂无数据',
                renderVertical: 'basic',
                resizableColumn: true,
            });
        });
    } else {
        if (queryTabulators[actionId]) { queryTabulators[actionId].destroy(); queryTabulators[actionId] = null; }
        tableBox.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;min-height:200px;font-size:16px;color:#9ca3af;">📭 查询完成，无匹配数据</div>';
    }
}

// ===== 动作表单面板 =====
function openActionPanel(action) {
    currentAction = action;
    var panel = document.getElementById('action-modal-overlay');
    panel.style.display = 'flex';

    document.getElementById('action-title').textContent = action.label;
    document.getElementById('action-desc').textContent = action.description;

    var form = document.getElementById('param-form');
    form.innerHTML = '';
    action.params.forEach(function (p) {
        var row = document.createElement('div');
        row.className = 'form-row';
        var label = document.createElement('label');
        label.textContent = p.label;
        if (p.required) {
            var req = document.createElement('span');
            req.className = 'req';
            req.textContent = '*';
            label.appendChild(req);
        }
        row.appendChild(label);

        var input;
        if (p.type === 'enum') {
            input = document.createElement('select');
            p.options.forEach(function (opt) {
                var o = document.createElement('option');
                o.value = opt; o.textContent = opt;
                if (opt === p.default) o.selected = true;
                input.appendChild(o);
            });
        } else {
            input = document.createElement('input');
            input.type = p.type === 'date' ? 'date' : 'text';
            if (p.default) input.value = p.default;
        }
        input.dataset.name = p.name;
        row.appendChild(input);
        form.appendChild(row);
    });

    // 从当前 query 页签取勾选行作为候选 keys（从 rowKey 反解，不依赖缓存行）
    pendingKeys = [];
    if (currentQueryActionId && queryTabCache[currentQueryActionId] && queryTabCache[currentQueryActionId].loaded) {
        // 防御：表未下发业务键时 rowKey 对所有行同值（勾选会整体塌陷），禁止发起批量写
        var curQueryAction = null;
        for (var ci = 0; ci < allActions.length; ci++) {
            if (allActions[ci].id === currentQueryActionId) { curQueryAction = allActions[ci]; break; }
        }
        var bkList = curQueryAction && tableBusinessKeys[curQueryAction.table];
        if (!bkList || !bkList.length) {
            alert('表 ' + (curQueryAction ? curQueryAction.table : '') + ' 未配置业务键，无法按行定位写入');
            closeActionPanel();
            return;
        }
        var selectedSet = querySelectedRows[currentQueryActionId];
        if (!selectedSet || selectedSet.size === 0) {
            alert('请先勾选要操作的行');
            closeActionPanel();
            return;
        }
        // 从 rowKey 反解 pendingKeys：rowKey = JSON.stringify([v1, v2, ...])（按 bkList 顺序）
        pendingKeys = Array.from(selectedSet).map(function (rk) {
            var vals = JSON.parse(rk);
            var kv = {};
            bkList.forEach(function (col, idx) { kv[col] = vals[idx]; });
            return kv;
        });
    }

    // 打开模态框时自动调 dry-run，直接显示结果 + 确认写入按钮
    var btnRun = document.getElementById('btn-run');
    btnRun.className = 'btn btn-danger';
    // DELETE 类动作按钮文案专属化，避免与普通更新混淆
    btnRun.textContent = action.do === 'DELETE' ? '⚠ 确认删除' : '⚠ 确认写入';
    btnRun.onclick = function () { runAction(true); };
    runAction(false);  // 自动 dry-run
}

// ===== 行内按钮执行：只对当前行生效，复用 dry-run 模态框 =====
function runRowAction(actionId, rowKeyStr) {
    // 找到 action 配置
    var action = null;
    for (var i = 0; i < allActions.length; i++) {
        if (allActions[i].id === actionId) { action = allActions[i]; break; }
    }
    if (!action) { alert('未找到动作配置: ' + actionId); return; }

    // 从 rowKey 反解单个 key
    var bkList = tableBusinessKeys[action.table];
    if (!bkList || !bkList.length) {
        alert('表 ' + action.table + ' 未配置业务键，无法按行定位写入');
        return;
    }
    var vals = JSON.parse(rowKeyStr);
    var kv = {};
    bkList.forEach(function (col, idx) { kv[col] = vals[idx]; });

    // 直接打开模态框，pendingKeys 设为单行
    currentAction = action;
    pendingKeys = [kv];
    var panel = document.getElementById('action-modal-overlay');
    panel.style.display = 'flex';

    document.getElementById('action-title').textContent = action.label;
    document.getElementById('action-desc').textContent = action.description;

    // 清空参数表单（行内执行不显示 params 输入）
    document.getElementById('param-form').innerHTML = '';

    var btnRun = document.getElementById('btn-run');
    btnRun.className = 'btn btn-danger';
    btnRun.textContent = action.do === 'DELETE' ? '⚠ 确认删除' : '⚠ 确认写入';
    btnRun.onclick = function () { runAction(true); };
    runAction(false);  // 自动 dry-run
}

function closeActionPanel() {
    document.getElementById('action-modal-overlay').style.display = 'none';
    // 清掉上次的消息和预览明细
    var msgBox = document.querySelector('#action-modal-overlay .action-message');
    if (msgBox) msgBox.innerHTML = '';
    var preview = document.querySelector('#action-modal-overlay .preview-box');
    if (preview) preview.remove();
    currentAction = null;
}

// ===== dry-run 候选行明细预览（模态框内，仅业务键列，前 10 行） =====
function escHtml(s) {
    return String(s === null || s === undefined ? '' : s)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function renderPreviewTable(data) {
    var modalBody = document.querySelector('#action-modal-overlay > div');
    if (!modalBody) return;
    var old = modalBody.querySelector('.preview-box');
    if (old) old.remove();

    var rows = data.rows || [];
    if (rows.length === 0) return;

    // 预览只展示业务键列（candidate_keys 的键序），完整行数据量大且与定位无关
    var keys = Object.keys(rows[0]);
    var maxShow = 10;
    var shown = rows.slice(0, maxShow);

    var wrap = document.createElement('div');
    wrap.className = 'preview-box';
    var html =
        '<div style="max-height:200px; overflow:auto; border:1px solid #3e4451; border-radius:6px; margin-bottom:8px;">' +
        '<table style="width:100%; border-collapse:collapse; font-size:12px; color:#abb2bf;">' +
        '<tr>' + keys.map(function (k) {
            return '<th style="position:sticky;top:0;background:#21252b;padding:4px 8px;text-align:left;border-bottom:1px solid #3e4451;">' +
                   escHtml(k) + '</th>';
        }).join('') + '</tr>' +
        shown.map(function (r) {
            return '<tr>' + keys.map(function (k) {
                return '<td style="padding:4px 8px;border-bottom:1px solid #3e4451;">' + escHtml(r[k]) + '</td>';
            }).join('') + '</tr>';
        }).join('') +
        '</table></div>';
    if (rows.length > maxShow) {
        html += '<div style="font-size:11px;color:#828997;margin-bottom:8px;">仅展示前 ' + maxShow +
                ' 行，共 ' + rows.length + ' 行候选</div>';
    }
    wrap.innerHTML = html;

    // 插入到按钮行之前
    var btnRow = modalBody.querySelector('div[style*="gap:8px"]');
    if (btnRow) {
        modalBody.insertBefore(wrap, btnRow);
    } else {
        modalBody.appendChild(wrap);
    }
}

// ===== 表行数据加载 =====
// minimalLoadingMs：最小 loading 显示时长。翻页是高频小操作，传 0 不强制等待；
// 切表/首次加载/刷新时由调用方传入（默认 800ms），让用户感知到"正在查询"。
async function loadTableRows(minimalLoadingMs) {
    if (!currentBrowseTable) return;
    var seq = ++_tableRowsReqSeq;
    if (minimalLoadingMs === undefined) minimalLoadingMs = 800;
    // 表数据页签 loading 提示：表格区域居中大字（跟 query 无数据提示同位置）
    var msgBox = document.getElementById('table-browser-message');
    var tableBox = document.getElementById('table-browser-table');
    if (msgBox) msgBox.innerHTML = '';
    if (tableBox) {
        tableBox.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;min-height:300px;font-size:16px;color:#6b7280;">⏳ 正在查询数据…</div>';
    }

    var startTime = Date.now();
    try {
        var url = '/monitor/api/db-admin/tables/' + encodeURIComponent(currentBrowseTable) +
            '/rows?page=' + currentBrowsePage + '&page_size=' + currentBrowsePageSize;
        // 带上当前 filter 条件（后端参数化 WHERE）；无生效条件则不传
        var activeFilters = {};
        Object.keys(currentTableFilters).forEach(function (k) {
            if (currentTableFilters[k]) activeFilters[k] = currentTableFilters[k];
        });
        if (Object.keys(activeFilters).length) {
            url += '&filters=' + encodeURIComponent(JSON.stringify(activeFilters));
        }
        var resp = await DbAdminAuth.fetch(url);
        await ensureOk(resp);
        var data = await resp.json();
        // 已发出更新的请求（连点查询/快速翻页），先丢弃本次过期响应，不白等最小 loading
        if (seq !== _tableRowsReqSeq) return;
        // 翻页（minimalLoadingMs=0）不强制等待，连翻多页不累积延迟
        if (minimalLoadingMs > 0) {
            var elapsed = Date.now() - startTime;
            if (elapsed < minimalLoadingMs) {
                await new Promise(function (r) { setTimeout(r, minimalLoadingMs - elapsed); });
            }
        }

        // 渲染 filter-bar（首次加载时后端下发 filterable_columns；之后保持输入框不重建，避免输入中断）
        renderTableFilterBar(data.filterable_columns || []);

        currentBrowseTotal = data.total;
        var totalPages = Math.max(1, Math.ceil(data.total / currentBrowsePageSize));
        document.getElementById('table-meta').textContent =
            '共 ' + data.total + ' 行，第 ' + data.page + '/' + totalPages + ' 页';
        document.getElementById('table-page-info').textContent =
            '第 ' + data.page + ' / ' + totalPages + ' 页';

        if (tableBrowseTable) { tableBrowseTable.destroy(); tableBrowseTable = null; }

        // 行号列：从 1 开始，分页时按当前页偏移计算
        var pageOffset = (data.page - 1) * data.page_size;
        var rowNumCol = {
            title: '<div style="font-weight:600;">#</div>',
            field: '_row_num',
            hozAlign: 'center',
            headerHozAlign: 'center',
            width: 70,
            formatter: function (cell) {
                return pageOffset + cell.getRow().getPosition();
            },
            cellClick: function () {},  // 占位，避免 click 高亮干扰
            cssClass: 'row-num-cell',
        };

        var columns = [rowNumCol].concat(data.columns.map(function (c) {
            var titleHtml = '<div style="font-weight:600;">' + c.title + '</div>' +
                            '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + c.name + '</div>' +
                            '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + c.type + '</div>';
            var col = {
                title: titleHtml,
                field: c.name,
                hozAlign: 'center',
                headerHozAlign: 'center',
            };
            if (c.width) col.width = c.width;
            if (c.missing) {
                // 数据库不存在的列：整列降级，显示灰色 "—"
                col.title = '<div style="font-weight:600;color:#9ca3af;">' + c.title + ' <span style="font-size:10px;">（库中缺失）</span></div>' +
                            '<div style="font-size:10px;font-weight:normal;color:#d1d5db;">' + c.type + '</div>';
                col.formatter = function () { return '<span style="color:#d1d5db;">—</span>'; };
                col.cellStyle = { "background-color": "#f9fafb" };
            }
            return col;
        }));

        // Tabulator 在 flex:1 容器里读 100% 高度会算错，等布局完成后手动取容器实际像素
        requestAnimationFrame(function () {
            var containerH = tableBox.offsetHeight;
            if (!containerH || containerH < 100) containerH = 500;

            tableBrowseTable = new Tabulator(tableBox, {
                data: data.rows,
                columns: columns,
                layout: 'fitDataStretch',
                height: containerH,
                placeholder: '暂无数据',
                renderVertical: 'basic',
            });
        });
    } catch (e) {
        if (e.code === 'unauthorized') {
            DbAdminAuth.showLogin();
            return;
        }
        if (seq !== _tableRowsReqSeq) return;  // 过期请求的失败不展示，避免覆盖新查询结果
        document.getElementById('table-browser-message').innerHTML =
            '<div class="result-message msg-error">加载失败：' + e.message + '</div>';
    }
}

async function gotoTablePage(delta) {
    if (currentQueryActionId && queryTabCache[currentQueryActionId] && queryTabCache[currentQueryActionId].loaded) {
        // query 页签：后端分页翻页
        var state = queryPageState[currentQueryActionId];
        var totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
        var next = state.page + delta;
        if (next < 1 || next > totalPages) return;
        state.page = next;
        await loadQueryAction(currentQueryActionId);
        return;
    }
    // 表数据页签：后端分页（翻页不强制最小 loading，连翻多页不累积延迟）
    var totalPages = Math.max(1, Math.ceil(currentBrowseTotal / currentBrowsePageSize));
    var next = currentBrowsePage + delta;
    if (next < 1 || next > totalPages) return;
    currentBrowsePage = next;
    await loadTableRows(0);
}

// 刷新当前页签（表数据重新查 / query 清缓存重新加载）
async function refreshCurrentTab() {
    // 清空当前 query 的勾选状态
    if (currentQueryActionId && querySelectedRows[currentQueryActionId]) {
        querySelectedRows[currentQueryActionId].clear();
    }
    if (currentQueryActionId && queryTabCache[currentQueryActionId]) {
        // query 页签：清缓存重新加载
        delete queryTabCache[currentQueryActionId];
        if (queryTabulators[currentQueryActionId]) {
            queryTabulators[currentQueryActionId].destroy();
            queryTabulators[currentQueryActionId] = null;
        }
        // 手动设置表格区域 loading 提示（switchViewTab 没被调用）
        var pane = document.getElementById('pane-query-' + currentQueryActionId);
        var tableBox = pane ? pane.querySelector('.query-table') : null;
        if (tableBox) tableBox.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;min-height:300px;font-size:16px;color:#6b7280;">⏳ 正在查询数据…</div>';
        await loadQueryAction(currentQueryActionId);
    } else {
        // 表数据页签：重新查当前页（loadTableRows 内部已设置 loading）
        await loadTableRows();
    }
}

// ===== 执行动作 =====
async function runAction(confirm) {
    if (!currentAction) return;

    // DELETE 真实执行前二次确认（dry-run 预览后用户点「确认删除」时再拦一道，防误删不可恢复）
    if (confirm && currentAction.do === 'DELETE') {
        if (!window.confirm('此操作将永久删除勾选行，无法恢复。确认继续？')) return;
    }

    var params = {};
    document.querySelectorAll('#param-form input, #param-form select').forEach(function (el) {
        if (el.value) params[el.dataset.name] = el.value;
    });

    var btnRun = document.getElementById('btn-run');
    btnRun.disabled = true;

    try {
        var resp = await DbAdminAuth.fetch('/monitor/api/db-admin/actions/' + currentAction.id + '/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ params: params, confirm: confirm, keys: pendingKeys })
        });
        await ensureOk(resp);
        var data = await resp.json();
        showResult(data);
    } catch (e) {
        if (e.code === 'unauthorized') {
            DbAdminAuth.showLogin();
            return;
        }
        showMessage('error', '请求失败：' + e.message);
    } finally {
        btnRun.disabled = false;
    }
}

// ===== 动作结果展示（batch_update：直接在模态框里显示，不切页签） =====
function showResult(data) {
    if (data.kind === 'batch_update' && !data.confirmed) {
        // 缓存候选键值集合，确认写入时回传后端
        pendingKeys = data.candidate_keys || [];
        showMessage('warn', data.message + '。确认无误后点击「⚠ 确认写入」');
        renderPreviewTable(data);
    } else if (data.kind === 'batch_update' && data.confirmed) {
        pendingKeys = [];
        showMessage(data.success > 0 ? 'success' : 'error', data.message);
        // 写库完成：标记表数据过期（切回表数据页签时刷新），刷新当前 query 页签
        tableDataStale = true;
        // 清空勾选：写库影响面覆盖 action 的 for_query 全部页签（不止当前页签），
        // 必须在 closeActionPanel（会置空 currentAction）之前取 for_query；
        // loadQueryAction 不再做跨页勾选清理，陈旧勾选残留会误导用户，这里统一清干净
        var affectedQueries = (currentAction && currentAction.for_query) || [];
        affectedQueries.concat([currentQueryActionId]).forEach(function (qid) {
            if (qid && querySelectedRows[qid]) querySelectedRows[qid].clear();
        });
        closeActionPanel();
        if (currentQueryActionId) {
            // 销毁当前 query 的 Tabulator 并清缓存，然后重新加载
            if (queryTabulators[currentQueryActionId]) {
                queryTabulators[currentQueryActionId].destroy();
                queryTabulators[currentQueryActionId] = null;
            }
            delete queryTabCache[currentQueryActionId];
            loadQueryAction(currentQueryActionId);
        }
    }
}

function showMessage(type, text) {
    // 在模态框里显示消息（复用 action-desc 下方的区域）
    var modalBody = document.querySelector('#action-modal-overlay > div');
    if (!modalBody) return;
    var msgBox = modalBody.querySelector('.action-message');
    if (!msgBox) {
        msgBox = document.createElement('div');
        msgBox.className = 'action-message';
        // 插入到按钮行之前
        var btnRow = modalBody.querySelector('div[style*="gap:8px"]');
        if (btnRow) {
            modalBody.insertBefore(msgBox, btnRow);
        } else {
            modalBody.appendChild(msgBox);
        }
    }
    msgBox.innerHTML = '<div class="result-message msg-' + type + '">' + text + '</div>';
}
