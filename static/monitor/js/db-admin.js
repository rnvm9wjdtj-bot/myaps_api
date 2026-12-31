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

// ===== 表列表（左栏） =====
function renderTableList(tables) {
    var container = document.getElementById('table-list');
    container.innerHTML = '';
    tables.forEach(function (t) {
        var div = document.createElement('div');
        div.className = 'action-item';
        div.style.padding = '6px 10px';
        div.style.marginBottom = '2px';
        div.style.fontSize = '13px';
        div.dataset.name = t;
        // 表有预设动作时加个小标记
        var hasAction = allActions.some(function (a) { return a.table === t; });
        div.innerHTML = '📄 ' + t + (hasAction ? ' <span style="color:#f59e0b;font-size:11px;">⚡</span>' : '');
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
    document.getElementById('table-title').textContent = tableName;

    // 渲染该表的动作按钮
    renderActionBar(tableName);

    await loadTableRows();
}

function renderActionBar(tableName) {
    var btnContainer = document.getElementById('action-bar-buttons');
    btnContainer.innerHTML = '';
    var tableActions = allActions.filter(function (a) { return a.table === tableName; });

    if (tableActions.length === 0) {
        btnContainer.innerHTML = '<span style="font-size:12px;color:#9ca3af;">（该表暂无预设动作）</span>';
        return;
    }
    tableActions.forEach(function (a) {
        var btn = document.createElement('button');
        btn.className = 'btn ' + (a.kind === 'batch_update' ? 'btn-danger' : 'btn-primary');
        btn.style.fontSize = '12px';
        btn.style.padding = '4px 10px';
        btn.textContent = (a.kind === 'batch_update' ? '⚡ ' : '🔍 ') + a.label;
        btn.onclick = function () { openActionPanel(a); };
        btnContainer.appendChild(btn);
    });
}

// ===== 视图 Tab 切换 =====
function switchViewTab(tab) {
    var paneTable = document.getElementById('pane-table');
    var paneResult = document.getElementById('pane-result');
    var tabTable = document.getElementById('tab-pane-table');
    var tabResult = document.getElementById('tab-pane-result');
    if (tab === 'table') {
        paneTable.style.display = 'flex';
        paneResult.style.display = 'none';
        tabTable.classList.add('active');
        tabResult.classList.remove('active');
    } else {
        paneTable.style.display = 'none';
        paneResult.style.display = 'flex';
        tabTable.classList.remove('active');
        tabResult.classList.add('active');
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

    pendingKeys = [];  // 打开新动作面板时清空上次的预览候选集
    document.getElementById('btn-confirm').style.display = 'none';
}

function closeActionPanel() {
    document.getElementById('action-modal-overlay').style.display = 'none';
    currentAction = null;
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
    var btnConfirm = document.getElementById('btn-confirm');
    btnRun.disabled = true;
    if (btnConfirm) btnConfirm.disabled = true;

    try {
        var resp = await OmAuth.fetchWithAuth('/monitor/api/db-admin/actions/' + currentAction.id + '/run', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ params: params, confirm: confirm, keys: confirm ? pendingKeys : [] })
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
        if (btnConfirm) btnConfirm.disabled = false;
    }
}

// ===== 动作结果展示 =====
function showResult(data) {
    var msgBox = document.getElementById('result-message');
    var tableBox = document.getElementById('result-table');
    tableBox.innerHTML = '';

    if (data.kind === 'query') {
        showMessage('info', '查询完成，共 ' + data.total + ' 行');
        // 查询类：执行完自动关闭模态框，切到结果视图
        closeActionPanel();
        switchViewTab('result');
    } else if (data.kind === 'batch_update' && !data.confirmed) {
        // 缓存候选键值集合，确认写入时回传后端，保证「预览 = 写入」
        pendingKeys = data.candidate_keys || [];
        var truncNote = (data.preview_limit && data.will_affect >= data.preview_limit)
            ? '（已达预览上限 ' + data.preview_limit + ' 行，可能还有更多记录未列出；确认写入仅作用于以上列出的行）'
            : '';
        showMessage('warn', data.message + truncNote + '。确认无误后点击「⚠ 确认写入」');
        // dry-run：保持模态框打开，切到结果视图展示候选行
        switchViewTab('result');
        document.getElementById('btn-confirm').style.display = 'inline-block';
    } else if (data.kind === 'batch_update' && data.confirmed) {
        pendingKeys = [];
        showMessage(data.success > 0 ? 'success' : 'error', data.message);
        document.getElementById('btn-confirm').style.display = 'none';
        // 写库完成：自动关闭模态框，切回表数据视图（让用户看到刷新后的表）
        closeActionPanel();
        switchViewTab('table');
        if (currentBrowseTable) loadTableRows();
    }

    // 更新结果 tab 徽标
    var badge = document.getElementById('result-tab-badge');
    var rowCount = data.rows ? data.rows.length : 0;
    if (rowCount > 0) {
        badge.textContent = rowCount;
        badge.style.display = 'inline-block';
    } else {
        badge.style.display = 'none';
    }

    if (data.rows && data.rows.length > 0) {
        if (actionTable) { actionTable.destroy(); actionTable = null; }

        // 列定义：复用 table-browser 同一套 title/type/width/missing 渲染逻辑
        var columns = data.columns.map(function (c) {
            // 兼容旧格式（纯字符串列名）和新格式（dict）
            var name = typeof c === 'string' ? c : c.name;
            var title = typeof c === 'string' ? c : (c.title || name);
            var ftype = typeof c === 'string' ? '' : (c.type || '');
            var width = typeof c === 'string' ? null : c.width;
            var missing = typeof c === 'string' ? false : (c.missing || false);

            var titleHtml = '<div style="font-weight:600;">' + title + '</div>' +
                            '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + name + '</div>' +
                            (ftype ? '<div style="font-size:10px;font-weight:normal;color:#9ca3af;">' + ftype + '</div>' : '');
            var col = {
                title: titleHtml,
                field: name,
                hozAlign: 'center',
                headerHozAlign: 'center',
            };
            if (width) col.width = width;
            if (missing) {
                col.title = '<div style="font-weight:600;color:#9ca3af;">' + title + ' <span style="font-size:10px;">（库中缺失）</span></div>';
                col.formatter = function () { return '<span style="color:#d1d5db;">—</span>'; };
                col.cellStyle = { "background-color": "#f9fafb" };
            }
            return col;
        });

        actionTable = new Tabulator(tableBox, {
            data: data.rows,
            columns: columns,
            layout: 'fitDataStretch',
            height: '300px',
            pagination: 'local',
            paginationSize: 20,
        });
    }
}

function showMessage(type, text) {
    var box = document.getElementById('result-message');
    box.innerHTML = '<div class="result-message msg-' + type + '">' + text + '</div>';
}
