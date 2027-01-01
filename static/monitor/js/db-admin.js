/**
 * db-admin.js — 主账套数据管理页逻辑
 * 依赖：om-auth.js (OmAuth), tabulator.min.js (Tabulator)
 *
 * 布局：左栏表列表；右栏表数据 + 该表的预设动作按钮（动态）
 */

// ===== 全局状态 =====
var allActions = [];             // 全部预设动作（从后端拉取）
var allTables = [];              // 全部表名缓存
var currentAction = null;        // 当前选中的动作
var pendingKeys = [];            // batch_update dry-run 返回的候选键值集合（确认写入时回传）
var querySelectedRows = {};      // {actionId: Set<rowKey>} 记录勾选行（以业务键组合为标识，跨数据重载稳定）
var tableBusinessKeys = {};      // {tableName: [业务键列名]}，boot 时从后端拉取
var queryFilters = {};           // {actionId: {字段名: 输入值}} 当前过滤条件（前端本地过滤）

// 行的业务键组合标识（JSON 序列化；数据重载后键不变的行保持勾选，行号仅用于显示）
function rowKey(actionId, row) {
    var action = null;
    for (var i = 0; i < allActions.length; i++) {
        if (allActions[i].id === actionId) { action = allActions[i]; break; }
    }
    var keys = (action && tableBusinessKeys[action.table]) || [];
    return JSON.stringify(keys.map(function (k) { return row[k]; }));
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

// 全选/取消全选（对过滤后显示的行集生效，不限当前页；无 filter 时即全部查询结果）
function toggleQuerySelectAll(actionId, checked) {
    if (!querySelectedRows[actionId]) querySelectedRows[actionId] = new Set();
    var cached = queryTabCache[actionId];
    if (checked) {
        if (cached && cached.data && cached.data.rows) {
            // 与显示口径一致：全选作用于当前过滤后行集，而非全部缓存行
            applyQueryFilter(actionId, cached.data.rows).forEach(function (row) {
                querySelectedRows[actionId].add(rowKey(actionId, row));
            });
        }
    } else {
        // 与全选口径一致：仅取消当前过滤后行集内的勾选，过滤范围外的历史勾选保留
        var cachedRows = (cached && cached.data && cached.data.rows) || [];
        applyQueryFilter(actionId, cachedRows).forEach(function (row) {
            querySelectedRows[actionId].delete(rowKey(actionId, row));
        });
    }
    // 重渲染当前 pane，checkbox 状态由 formatter 从 Set 恢复（页码状态保留）
    if (cached && cached.data) renderQueryPane(actionId, cached.data);
}

// ===== filter-bar：输入变化时更新条件、重置到第 1 页、重渲染 =====
function onQueryFilterInput(actionId) {
    var pane = document.getElementById('pane-query-' + actionId);
    if (!pane) return;
    if (!queryFilters[actionId]) queryFilters[actionId] = {};
    // 收集该 pane 下所有 filter input 的当前值
    pane.querySelectorAll('.query-filter-input').forEach(function (inp) {
        var v = inp.value.trim();
        if (v) queryFilters[actionId][inp.dataset.field] = v.toLowerCase();
        else delete queryFilters[actionId][inp.dataset.field];
    });
    // 输入变化重置到第 1 页（避免过滤后停留在越界页）
    if (queryPageState[actionId]) queryPageState[actionId].page = 1;
    var cached = queryTabCache[actionId];
    if (cached && cached.data) renderQueryPane(actionId, cached.data);
}

// 对缓存行集应用 filter 条件（大小写不敏感的包含匹配），返回过滤后的行集
function applyQueryFilter(actionId, rows) {
    var conds = queryFilters[actionId];
    if (!conds) return rows;
    var fields = Object.keys(conds);
    if (!fields.length) return rows;
    return rows.filter(function (row) {
        return fields.every(function (f) {
            var v = row[f];
            if (v === null || v === undefined) return false;
            return String(v).toLowerCase().indexOf(conds[f]) >= 0;
        });
    });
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
// query 页签前端分页状态：actionId -> {page, pageSize}
var queryPageState = {};
var DEFAULT_QUERY_PAGE_SIZE = 20;

// query 页签懒加载缓存：actionId -> {data, table, loaded, loading}
var queryTabCache = {};
// 动态生成的 query Tabulator 实例集合
var queryTabulators = {};
// 当前激活的 query 页签 id（action 从哪个 query pane 发起）
var currentQueryActionId = null;
// 表数据页签数据是否已过期（批量写库后置 true，切回表数据页签时刷新）
var tableDataStale = false;

// ===== 初始化 =====
document.addEventListener('DOMContentLoaded', function () {
    if (!OmAuth.getToken()) {
        document.getElementById('auth-overlay').style.display = 'flex';
        return;
    }
    boot();
});

async function doLogin() {
    var pwd = document.getElementById('auth-password').value;
    document.getElementById('auth-error').textContent = '';
    var r = await OmAuth.login(pwd);
    if (r.success) {
        document.getElementById('auth-overlay').style.display = 'none';
        boot();
    } else {
        document.getElementById('auth-error').textContent = '登录失败：' + (r.error || '未知错误');
    }
}

// ===== 响应检查：非 2xx 时取 detail 抛错（401 已由 om-auth.js 拦截） =====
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
            OmAuth.fetchWithAuth('/monitor/api/db-admin/actions'),
            OmAuth.fetchWithAuth('/monitor/api/db-admin/tables')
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
            document.getElementById('auth-overlay').style.display = 'flex';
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
        // filter-bar：query 配置了 filterable 字段时，在 toolbar 渲染「字段名 + 输入框」
        // 前端本地过滤（不重新查库），输入变化时重置到第 1 页
        var filterBarHtml = '';
        if (a.filterable && a.filterable.length) {
            filterBarHtml = '<div class="query-filter-bar" style="display:flex; gap:6px; align-items:center; flex-wrap:wrap;">';
            a.filterable.forEach(function (f) {
                filterBarHtml +=
                    '<span style="font-size:11px; color:#6b7280;">' + f + '</span>' +
                    '<input type="text" class="query-filter-input" data-field="' + f +
                    '" data-action-id="' + a.id + '" placeholder="筛选" ' +
                    'style="font-size:12px; padding:2px 6px; width:110px;" ' +
                    'oninput="onQueryFilterInput(\'' + a.id + '\')">';
            });
            filterBarHtml += '</div>';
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
               a.for_query && a.for_query.indexOf(queryActionId) >= 0;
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
                var qTotal = cached.data.rows.length;
                var qTotalPages = Math.max(1, Math.ceil(qTotal / qState.pageSize));
                document.getElementById('table-page-info').textContent = '第 ' + qState.page + ' / ' + qTotalPages + ' 页';
                document.getElementById('table-meta').textContent = '共 ' + qTotal + ' 行，第 ' + qState.page + '/' + qTotalPages + ' 页';
            }
        }
    }
}

// ===== 懒加载 query 动作 =====
async function loadQueryAction(actionId) {
    var cache = queryTabCache[actionId];
    if (cache && cache.loading) return;  // 防止重复请求

    queryTabCache[actionId] = { loading: true, loaded: false };
    var pane = document.getElementById('pane-query-' + actionId);
    var msgBox = pane ? pane.querySelector('.query-message') : null;
    // 注意：不要清掉 msgBox！switchViewTab 刚设置了「⏳ 加载中…」，
    // 这里清掉会导致 loading 一闪而过。renderQueryPane 拿到结果后会统一清。

    var startTime = Date.now();
    try {
        var resp = await OmAuth.fetchWithAuth('/monitor/api/db-admin/actions/' + actionId + '/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ params: {}, confirm: false, keys: [] })
        });
        await ensureOk(resp);
        var data = await resp.json();
        // query 通常很快（几十 ms），loading 占位一闪而过用户看不到。
        // 强制 loading 至少显示 800ms，让用户感知到"正在查询"
        var elapsed = Date.now() - startTime;
        if (elapsed < 800) {
            await new Promise(function (r) { setTimeout(r, 800 - elapsed); });
        }

        queryTabCache[actionId] = { loading: false, loaded: true, data: data };
        // 清理已失效的勾选：业务键组合已不在新行集中（写库后行退出结果集，
        // 键标识不受行号漂移影响）；键仍存在的行保持勾选
        if (querySelectedRows[actionId]) {
            var validKeys = {};
            (data.rows || []).forEach(function (row) { validKeys[rowKey(actionId, row)] = true; });
            Array.from(querySelectedRows[actionId]).forEach(function (k) {
                if (!validKeys[k]) querySelectedRows[actionId].delete(k);
            });
        }
        renderQueryPane(actionId, data);
    } catch (e) {
        queryTabCache[actionId] = { loading: false, loaded: false };
        if (msgBox) msgBox.innerHTML = '<div class="result-message msg-error">查询失败：' + e.message + '</div>';
    }
}

// ===== 渲染 query 结果到对应 pane（前端切片分页） =====
function renderQueryPane(actionId, data) {
    var pane = document.getElementById('pane-query-' + actionId);
    if (!pane) return;
    var msgBox = pane.querySelector('.query-message');
    var tableBox = pane.querySelector('.query-table');
    // 清掉 toolbar 的「⏳ 加载中…」
    if (msgBox) msgBox.innerHTML = '';
    tableBox.innerHTML = '';

    // 初始化分页状态：page_size 由后端 query 配置下发，默认兜底 20
    var pageSize = (data.page_size && data.page_size > 0) ? data.page_size : DEFAULT_QUERY_PAGE_SIZE;
    if (!queryPageState[actionId]) {
        queryPageState[actionId] = { page: 1, pageSize: pageSize };
    } else if (!queryPageState[actionId].pageSize) {
        queryPageState[actionId].pageSize = pageSize;
    }
    var state = queryPageState[actionId];

    // 应用 filter-bar 过滤（前端本地，不重新查库）：分页/显示基于过滤后行集，
    // 但 data.rows（action 候选、全选）仍用全部缓存行，不受 filter 影响
    var filteredRows = applyQueryFilter(actionId, data.rows || []);
    var total = filteredRows.length;
    var totalPages = Math.max(1, Math.ceil(total / state.pageSize));
    // 越界保护
    if (state.page > totalPages) state.page = totalPages;

    // 截断提示：后端从 SQL LIMIT 自算 truncated 下发（前端不再依赖 preview_limit）
    var rawTotal = data.rows ? data.rows.length : 0;
    var truncNote = data.truncated
        ? '<span class="result-message msg-warn">已达预览上限（' + rawTotal +
          ' 行），可能还有更多记录未列出</span>'
        : '';
    // 过滤生效时额外提示当前显示范围
    var filterNote = (rawTotal !== total)
        ? '<span class="result-message msg-info">过滤后 ' + total + ' / 共 ' + rawTotal + ' 行</span>'
        : '';
    // 两条提示放同一行（flex 横向排列，间距 gap）
    msgBox.innerHTML = (filterNote || truncNote)
        ? '<div style="display:flex; flex-wrap:wrap; gap:12px; margin-bottom:8px;">' + filterNote + truncNote + '</div>'
        : '';

    // 更新统一翻页控件
    document.getElementById('table-page-info').textContent = '第 ' + state.page + ' / ' + totalPages + ' 页';
    document.getElementById('table-meta').textContent = '共 ' + total + ' 行，第 ' + state.page + '/' + totalPages + ' 页';

    if (total > 0) {
        // 前端切片：当前页的行（基于过滤后行集）
        var start = (state.page - 1) * state.pageSize;
        var pageRows = filteredRows.slice(start, start + state.pageSize);

        // 预计算行号：避免 renderVertical:basic 模式下 getPosition() 返回 undefined
        var pageOffset = (state.page - 1) * state.pageSize;
        pageRows.forEach(function (row, idx) {
            row._row_num = pageOffset + idx + 1;
        });

        // 销毁旧 Tabulator（如果有）
        if (queryTabulators[actionId]) { queryTabulators[actionId].destroy(); queryTabulators[actionId] = null; }

        // checkbox 列：手动渲染，不用 Tabulator 内置 selectableRows（basic 渲染模式不兼容）
        var checkboxCol = {
            title: '<input type="checkbox" id="query-select-all-' + actionId +
                   '" title="全选/取消全选（对过滤后显示的行集生效，不限当前页）" onclick="toggleQuerySelectAll(\'' + actionId + '\', this.checked)">',
            field: '_selected',
            hozAlign: 'center',
            headerHozAlign: 'center',
            width: 40,
            sorter: false,             // 禁用排序
            headerSort: false,
            formatter: function (cell) {
                var row = cell.getRow().getData();
                // 勾选标识统一用业务键组合 rowKey（跨页/跨数据重载稳定），不用行号；
                // key 是 JSON 字符串含引号，放 data 属性由 escHtml 转义，点击事件用委托绑定（见下方 bind）
                var rk = rowKey(actionId, row);
                var isChecked = querySelectedRows[actionId] && querySelectedRows[actionId].has(rk);
                return '<input type="checkbox" class="query-row-checkbox" data-row-key="' + escHtml(rk) + '"' +
                    (isChecked ? ' checked' : '') + '>';
            },
            cellClick: function (e, cell) { e.stopPropagation(); },
        };

        // 行号列：跟表数据页签一致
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
            if (!c) return null;  // 防御：跳过 undefined 元素
            var name = typeof c === 'string' ? c : c.name;
            var title = typeof c === 'string' ? c : (c.title || name);
            var ftype = typeof c === 'string' ? '' : (c.type || '');
            if (!name) return null;  // 跳过无名字段

            var titleHtml = '<div style="font-weight:600;">' + title + '</div>' +
                            '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + name + '</div>' +
                            (ftype ? '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + ftype + '</div>' : '');
            return {
                title: titleHtml,
                field: name,
                hozAlign: 'center',
                headerHozAlign: 'center',
                maxWidth: 400,
                formatter: 'plaintext',
                variableHeight: true,
                // 允许换行不截断
                cellClick: function () {},
            };
        }).filter(Boolean));

        // 行勾选委托事件：绑在容器上（Tabulator 每次重渲染行都会重建 checkbox，容器不变），
        // 同一 pane 的容器只绑一次；pane 内表格专属，actionId 闭包安全
        if (!tableBox._rowSelectBound) {
            tableBox._rowSelectBound = true;
            tableBox.addEventListener('click', function (e) {
                var cb = e.target;
                if (!cb || !cb.classList || !cb.classList.contains('query-row-checkbox')) return;
                e.stopPropagation();
                toggleQueryRowSelect(actionId, cb.dataset.rowKey, cb.checked);
            });
        }

        requestAnimationFrame(function () {
            var containerH = tableBox.offsetHeight;
            if (!containerH || containerH < 100) containerH = 500;

            queryTabulators[actionId] = new Tabulator(tableBox, {
                data: pageRows,
                columns: columns,
                layout: 'fitDataStretch',
                height: containerH,
                placeholder: '暂无数据',
                renderVertical: 'basic',
                resizableColumn: true,
            });
        });
    } else {
        // 无数据：表格区域居中醒目提示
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

    // 从当前 query 页签取勾选行作为候选 keys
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
        var allRows = queryTabCache[currentQueryActionId].data.rows;
        // 过滤条件与 checkbox formatter / 全选一致：统一用业务键 rowKey，不用行号（行号翻页后会重叠误匹配）
        pendingKeys = allRows.filter(function (row) {
            return selectedSet.has(rowKey(currentQueryActionId, row));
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
        var resp = await OmAuth.fetchWithAuth(url);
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
            document.getElementById('auth-overlay').style.display = 'flex';
            return;
        }
        if (seq !== _tableRowsReqSeq) return;  // 过期请求的失败不展示，避免覆盖新查询结果
        document.getElementById('table-browser-message').innerHTML =
            '<div class="result-message msg-error">加载失败：' + e.message + '</div>';
    }
}

async function gotoTablePage(delta) {
    if (currentQueryActionId && queryTabCache[currentQueryActionId] && queryTabCache[currentQueryActionId].loaded) {
        // query 页签：前端切片分页（total 用过滤后行集，与 renderQueryPane 的 totalPages 口径一致）
        var state = queryPageState[currentQueryActionId];
        var total = applyQueryFilter(currentQueryActionId, queryTabCache[currentQueryActionId].data.rows || []).length;
        var totalPages = Math.max(1, Math.ceil(total / state.pageSize));
        var next = state.page + delta;
        if (next < 1 || next > totalPages) return;
        state.page = next;
        renderQueryPane(currentQueryActionId, queryTabCache[currentQueryActionId].data);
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
        var resp = await OmAuth.fetchWithAuth('/monitor/api/db-admin/actions/' + currentAction.id + '/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ params: params, confirm: confirm, keys: pendingKeys })
        });
        await ensureOk(resp);
        var data = await resp.json();
        showResult(data);
    } catch (e) {
        if (e.code === 'unauthorized') {
            document.getElementById('auth-overlay').style.display = 'flex';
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
