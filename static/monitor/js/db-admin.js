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
var actionTable = null;          // 动作结果 Tabulator
var tableBrowseTable = null;     // 表浏览 Tabulator
var currentBrowseTable = null;   // 当前浏览的表名
var currentBrowsePage = 1;
var currentBrowsePageSize = 1000;
var currentBrowseTotal = 0;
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
        allTables = tableData.tables || [];
        renderTableList(allTables);

        document.getElementById('table-filter').addEventListener('input', function (e) {
            var kw = e.target.value.trim().toLowerCase();
            renderTableList(allTables.filter(function (t) {
                return !kw || t.toLowerCase().includes(kw);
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
        div.dataset.name = t;
        // 表有预设动作时加个小标记
        var hasAction = allActions.some(function (a) { return a.table === t; });
        div.innerHTML = t + (hasAction ? ' <span style="color:#f59e0b;font-size:11px;">⚡</span>' : '');
        div.onclick = function () { browseTable(t, div); };
        container.appendChild(div);
    });
}

// ===== 表浏览 + 动作按钮 =====
async function browseTable(tableName, el) {
    document.querySelectorAll('#table-list .action-item').forEach(function (n) { n.classList.remove('active'); });
    if (el) el.classList.add('active');

    currentBrowseTable = tableName;
    currentBrowsePage = 1;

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
        btn.textContent = '🔍 ' + a.label;
        if (a.description) btn.title = a.description;
        btn.onclick = function () { switchViewTab('query:' + a.id); };
        tabContainer.appendChild(btn);

        // 对应 pane（初始隐藏），顶部预留 action-bar 位置
        var pane = document.createElement('div');
        pane.id = 'pane-query-' + a.id;
        pane.style.cssText = 'display:none; flex-direction:column; flex:1; min-height:0; overflow:hidden;';
        pane.innerHTML =
            '<div class="query-toolbar" style="display:flex; gap:8px; align-items:center; flex-shrink:0; margin-bottom:8px;">' +
            '  <div class="query-action-bar" style="display:flex; gap:6px; align-items:center; flex:1;"></div>' +
            '  <div class="query-message" style="flex-shrink:0;"></div>' +
            '</div>' +
            '<div class="query-table" style="flex:1; min-height:0;"></div>';
        paneContainer.appendChild(pane);

        // 在该 query pane 里渲染 for_query 含此 query id 的 batch_update 按钮
        renderQueryActionBar(a.id, tableName);
    });
}

// ===== 清空 query 页签缓存和动态 DOM（切表时调用） =====
function clearQueryTabs() {
    Object.keys(queryTabulators).forEach(function (id) {
        if (queryTabulators[id]) { queryTabulators[id].destroy(); queryTabulators[id] = null; }
    });
    queryTabulators = {};
    queryTabCache = {};
    queryPageState = {};
}

// ===== query pane 内的 action-bar：渲染 for_query 含此 query id 的 batch_update =====
function renderQueryActionBar(queryActionId, tableName) {
    var pane = document.getElementById('pane-query-' + queryActionId);
    if (!pane) return;
    var bar = pane.querySelector('.query-action-bar');
    bar.innerHTML = '';

    var actions = allActions.filter(function (a) {
        return a.table === tableName && a.kind === 'batch_update' &&
               a.for_query && a.for_query.indexOf(queryActionId) >= 0;
    });

    if (actions.length === 0) return;

    actions.forEach(function (a) {
        var btn = document.createElement('button');
        btn.className = 'btn btn-danger';
        btn.style.fontSize = '12px';
        btn.style.padding = '4px 10px';
        btn.textContent = '⚡ ' + a.label;
        btn.onclick = function () { openActionPanel(a); };
        bar.appendChild(btn);
    });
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

        // 懒加载：未加载时触发
        if (!queryTabCache[actionId] || !queryTabCache[actionId].loaded) {
            loadQueryAction(actionId);
        } else {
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
    if (msgBox) msgBox.innerHTML = '<div class="result-message msg-info">查询中…</div>';

    try {
        var resp = await OmAuth.fetchWithAuth('/monitor/api/db-admin/actions/' + actionId + '/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ params: {}, confirm: false, keys: [] })
        });
        await ensureOk(resp);
        var data = await resp.json();

        queryTabCache[actionId] = { loading: false, loaded: true, data: data };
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
    tableBox.innerHTML = '';

    // 初始化分页状态
    if (!queryPageState[actionId]) {
        queryPageState[actionId] = { page: 1, pageSize: DEFAULT_QUERY_PAGE_SIZE };
    }
    var state = queryPageState[actionId];
    var total = data.rows ? data.rows.length : 0;
    var totalPages = Math.max(1, Math.ceil(total / state.pageSize));
    // 越界保护
    if (state.page > totalPages) state.page = totalPages;

    // 截断提示：SELECT 带 LIMIT N 时，返回行数达到 N 即可能还有更多记录未列出
    var truncNote = (data.preview_limit && total >= data.preview_limit)
        ? '<div class="result-message msg-warn" style="margin-bottom:8px;">已达预览上限 ' + data.preview_limit +
          ' 行，可能还有更多记录未列出</div>'
        : '';
    msgBox.innerHTML = truncNote;

    // 更新统一翻页控件
    document.getElementById('table-page-info').textContent = '第 ' + state.page + ' / ' + totalPages + ' 页';
    document.getElementById('table-meta').textContent = '共 ' + total + ' 行，第 ' + state.page + '/' + totalPages + ' 页';

    if (total > 0) {
        // 前端切片：当前页的行
        var start = (state.page - 1) * state.pageSize;
        var pageRows = data.rows.slice(start, start + state.pageSize);

        // 销毁旧 Tabulator（如果有）
        if (queryTabulators[actionId]) { queryTabulators[actionId].destroy(); queryTabulators[actionId] = null; }

        var columns = data.columns.map(function (c) {
            var name = typeof c === 'string' ? c : c.name;
            var title = typeof c === 'string' ? c : (c.title || name);
            var ftype = typeof c === 'string' ? '' : (c.type || '');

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
        });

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

    // 从当前 query 页签的缓存里提取 rows 作为候选 keys
    pendingKeys = [];
    if (currentQueryActionId && queryTabCache[currentQueryActionId] && queryTabCache[currentQueryActionId].loaded) {
        var cachedData = queryTabCache[currentQueryActionId].data;
        if (cachedData && cachedData.rows) {
            pendingKeys = cachedData.rows;
        }
    }

    // 打开模态框时自动调 dry-run，直接显示结果 + 确认写入按钮
    var btnRun = document.getElementById('btn-run');
    btnRun.className = 'btn btn-danger';
    btnRun.textContent = '⚠ 确认写入';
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
async function loadTableRows() {
    if (!currentBrowseTable) return;
    try {
        var url = '/monitor/api/db-admin/tables/' + encodeURIComponent(currentBrowseTable) +
            '/rows?page=' + currentBrowsePage + '&page_size=' + currentBrowsePageSize;
        var resp = await OmAuth.fetchWithAuth(url);
        await ensureOk(resp);
        var data = await resp.json();

        currentBrowseTotal = data.total;
        var totalPages = Math.max(1, Math.ceil(data.total / currentBrowsePageSize));
        document.getElementById('table-meta').textContent =
            '共 ' + data.total + ' 行，第 ' + data.page + '/' + totalPages + ' 页';
        document.getElementById('table-page-info').textContent =
            '第 ' + data.page + ' / ' + totalPages + ' 页';

        var tableBox = document.getElementById('table-browser-table');
        tableBox.innerHTML = '';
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
        document.getElementById('table-browser-message').innerHTML =
            '<div class="result-message msg-error">加载失败：' + e.message + '</div>';
    }
}

async function gotoTablePage(delta) {
    if (currentQueryActionId && queryTabCache[currentQueryActionId] && queryTabCache[currentQueryActionId].loaded) {
        // query 页签：前端切片分页
        var state = queryPageState[currentQueryActionId];
        var total = queryTabCache[currentQueryActionId].data.rows.length;
        var totalPages = Math.max(1, Math.ceil(total / state.pageSize));
        var next = state.page + delta;
        if (next < 1 || next > totalPages) return;
        state.page = next;
        renderQueryPane(currentQueryActionId, queryTabCache[currentQueryActionId].data);
        return;
    }
    // 表数据页签：后端分页
    var totalPages = Math.max(1, Math.ceil(currentBrowseTotal / currentBrowsePageSize));
    var next = currentBrowsePage + delta;
    if (next < 1 || next > totalPages) return;
    currentBrowsePage = next;
    await loadTableRows();
}

// ===== 执行动作 =====
async function runAction(confirm) {
    if (!currentAction) return;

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
