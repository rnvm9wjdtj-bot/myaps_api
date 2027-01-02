/**
 * MDS 数据库迁移控制器
 * 独立命名空间，不与 GlobalOpsController 冲突
 * 
 * 安全特性：
 * 1. 按钮默认隐藏且禁用
 * 2. 鼠标悬停右下角5秒后显示
 * 3. 点击前校验数据库权限
 * 4. 迁移执行类接口（check-permission/diff/execute）需一次性 OM 口令鉴权：
 *    token 只存 MdsFetchBridge 内存变量，页面刷新即失效，不落任何 storage；
 *    每次面板操作前 ensureOmAuth() 按需弹窗输入口令换取
 */
var MigrateController = (function() {
    // 原生 fetch 快照：OM 握手类请求不经全局桥，避免被误注/误拦
    var rawFetch = window.fetch.bind(window);

    var API = {
        checkPermission: '/api/mds/migrate/check-permission',
        diff: '/api/mds/migrate/diff',
        execute: '/api/mds/migrate/execute',
        driftStatus: '/api/mds/migrate/drift-status',
        versions: '/api/mds/migrate/versions'
    };

    var HOVER_DELAY = 5000;

    var state = {
        diffData: null,
        isExecuting: false,
        hoverTimer: null,
        isUnlocked: false
    };

    var dom = {};

    function cacheDOM() {
        dom.migrateTriggerZone = document.getElementById('migrateTriggerZone');
        dom.migrateBtn = document.getElementById('migrateBtn');
        dom.migrateDialog = document.getElementById('migrateDialog');
        dom.migrateDiffBody = document.getElementById('migrateDiffBody');
        dom.migrateProgress = document.getElementById('migrateProgress');
        dom.migrateProgressBar = document.getElementById('migrateProgressBar');
        dom.migrateProgressText = document.getElementById('migrateProgressText');
        dom.migrateResult = document.getElementById('migrateResult');
        dom.migrateResultBody = document.getElementById('migrateResultBody');
        dom.confirmMigrateBtn = document.getElementById('confirmMigrateBtn');
        dom.closeMigrateDialogBtn = document.getElementById('closeMigrateDialogBtn');
        dom.closeMigrateResultBtn = document.getElementById('closeMigrateResultBtn');
        dom.migrateDriftBadge = document.getElementById('migrateDriftBadge');
    }

    function bindEvents() {
        if (dom.migrateTriggerZone) {
            dom.migrateTriggerZone.addEventListener('mouseenter', handleMouseEnter);
            dom.migrateTriggerZone.addEventListener('mouseleave', handleMouseLeave);
        }
        
        if (dom.migrateBtn) {
            dom.migrateBtn.addEventListener('click', handleMigrateClick);
        }
        if (dom.confirmMigrateBtn) {
            dom.confirmMigrateBtn.addEventListener('click', executeMigration);
        }
        if (dom.closeMigrateDialogBtn) {
            dom.closeMigrateDialogBtn.addEventListener('click', function() {
                var modal = bootstrap.Modal.getInstance(dom.migrateDialog);
                if (modal) modal.hide();
            });
        }
        if (dom.closeMigrateResultBtn) {
            dom.closeMigrateResultBtn.addEventListener('click', function() {
                var modal = bootstrap.Modal.getInstance(dom.migrateResult);
                if (modal) modal.hide();
            });
        }

        // 漂移徽标是常显提示通道，点击仍复用完整的权限校验 → diff → 确认弹窗流程
        if (dom.migrateDriftBadge) {
            dom.migrateDriftBadge.addEventListener('click', function(e) {
                e.stopPropagation();
                handleMigrateClick();
            });
            dom.migrateDriftBadge.addEventListener('keydown', function(e) {
                if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    handleMigrateClick();
                }
            });
        }
    }

    function handleMouseEnter() {
        if (state.hoverTimer) {
            clearTimeout(state.hoverTimer);
        }
        
        state.hoverTimer = setTimeout(function() {
            showButton();
        }, HOVER_DELAY);
    }

    function handleMouseLeave() {
        if (state.hoverTimer) {
            clearTimeout(state.hoverTimer);
            state.hoverTimer = null;
        }
        
        hideButton();
        state.isUnlocked = false;
    }

    function showButton() {
        if (dom.migrateBtn) {
            dom.migrateBtn.disabled = false;
            dom.migrateBtn.style.opacity = '1';
            dom.migrateBtn.style.pointerEvents = 'auto';
            dom.migrateBtn.style.transition = 'opacity 0.3s ease';
        }
    }

    function hideButton() {
        if (dom.migrateBtn) {
            dom.migrateBtn.disabled = true;
            dom.migrateBtn.style.opacity = '0';
            dom.migrateBtn.style.pointerEvents = 'none';
        }
    }

    /**
     * 运维口令输入模态框（type=password 掩码输入，替代明文回显的 prompt）。
     * 动态创建 DOM，无页面结构依赖；确认返回口令（可能为空串），取消返回 null。
     */
    function omPromptPassword() {
        return new Promise(function (resolve) {
            var ov = document.createElement('div');
            ov.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.55);z-index:10000;display:flex;align-items:center;justify-content:center;';
            ov.innerHTML =
                '<div style="background:#282c34;border:1px solid #3e4451;border-radius:10px;padding:24px;width:320px;font-family:inherit;">' +
                '<div style="font-size:15px;font-weight:600;color:#abb2bf;margin-bottom:4px;">🔐 运维口令验证</div>' +
                '<div style="font-size:12px;color:#5c6370;margin-bottom:14px;">数据库迁移属高危操作，口令一次性使用，不会被保存</div>' +
                '<input type="password" autocomplete="off" style="width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #3e4451;border-radius:6px;font-size:14px;margin-bottom:12px;background:#21252b;color:#abb2bf;">' +
                '<div style="display:flex;gap:8px;">' +
                '<button id="om-pwd-cancel" style="flex:1;padding:8px;background:#3e4451;color:#abb2bf;border:none;border-radius:6px;cursor:pointer;">取消</button>' +
                '<button id="om-pwd-ok" style="flex:1;padding:8px;background:#61afef;color:#282c34;border:none;border-radius:6px;cursor:pointer;font-weight:600;">确 认</button>' +
                '</div></div>';
            document.body.appendChild(ov);
            var input = ov.querySelector('input[type="password"]');
            function done(val) {
                document.removeEventListener('keydown', onKey, true);
                ov.remove();
                resolve(val);
            }
            function confirm() { done(input.value); }
            function onKey(e) {
                if (e.key === 'Enter') { e.preventDefault(); confirm(); }
                else if (e.key === 'Escape') { e.preventDefault(); done(null); }
            }
            ov.querySelector('#om-pwd-ok').addEventListener('click', confirm);
            ov.querySelector('#om-pwd-cancel').addEventListener('click', function () { done(null); });
            document.addEventListener('keydown', onKey, true);
            input.focus();
        });
    }

    /**
     * 确保持有有效的一次性 OM 凭证（迁移执行类接口只认 X-Om-Token）。
     * 无凭证时弹窗输入 ADMIN_PASSWORD，经 OmAuth 握手后只存内存变量；
     * 口令本身不存任何位置。窗口过期（401 om_unauthorized）后下次操作会重新弹窗。
     */
    async function ensureOmAuth() {
        if (MdsFetchBridge.getOmToken()) return true;
        var pwd = await omPromptPassword();
        if (!pwd) return false;  // 取消（null）或空口令均视为放弃
        var r = await MdsFetchBridge.omLogin(pwd);
        pwd = null;
        if (!r.success) {
            var tips = { wrong_password: '口令错误', too_many_attempts: '失败次数过多，已临时锁定', invalid_or_expired_nonce: '验证过期，请重试', auth_not_enabled: '运维口令未启用', network_error: '网络错误' };
            alert('OM 验证失败: ' + (tips[r.error] || r.error));
            return false;
        }
        return true;
    }

    // 迁移执行类请求用原生 fetch + 手动注 X-Om-Token，
    // 避免全局桥在 OM 过期时连带清掉 db-admin 登录态；
    // 401 时一次性凭证立即作废，下次操作重新弹窗输入口令
    async function omFetch(url, init) {
        init = init || {};
        var headers = new Headers(init.headers || {});
        if (MdsFetchBridge.getOmToken()) headers.set('X-Om-Token', MdsFetchBridge.getOmToken());
        init.headers = headers;
        return rawFetch(url, init).then(function(resp) {
            if (resp.status === 401) {
                MdsFetchBridge.clearOmToken();
                var e = new Error('OM 凭证已过期或失效，请重新输入口令');
                e.code = 'om_unauthorized';
                throw e;
            }
            return resp;
        });
    }

    async function checkPermission() {
        try {
            var response = await omFetch(API.checkPermission);
            var result = await response.json();
            
            if (result.success && result.data && result.data.has_permission) {
                return {
                    hasPermission: true,
                    user: result.data.user,
                    database: result.data.database
                };
            } else {
                var message = result.message || '权限不足';
                alert('数据库权限校验失败:\n' + message);
                return { hasPermission: false };
            }
        } catch (e) {
            alert('权限校验请求失败: ' + e.message);
            return { hasPermission: false };
        }
    }

    async function handleMigrateClick() {
        // 一次性 OM 鉴权：每次进入迁移面板都要求有效 OM 凭证（刷新后需重新输入）
        if (!await ensureOmAuth()) return;

        var permResult = await checkPermission();
        if (!permResult.hasPermission) {
            return;
        }
        
        state.isUnlocked = true;

        dom.migrateBtn.disabled = true;
        dom.migrateBtn.innerHTML = '<i class="bi bi-arrow-repeat spin-animation"></i>';

        try {
            var response = await omFetch(API.diff);
            var result = await response.json();

            if (result.success && result.data) {
                state.diffData = result.data;
                showConfirmDialog(result.data);
            } else {
                alert('差异检测失败: ' + (result.message || '未知错误'));
            }
        } catch (e) {
            alert('请求失败: ' + (e.message || e));
        } finally {
            dom.migrateBtn.disabled = false;
            dom.migrateBtn.innerHTML = '<i class="bi bi-database-gear"></i>';
        }
    }

    function showConfirmDialog(data) {
        var differences = data.differences || [];
        var totalTables = data.total_tables || 0;
        var totalFields = data.total_fields || 0;

        if (totalFields === 0) {
            alert('数据库结构已是最新，无需迁移');
            return;
        }

        var html = '<div class="alert alert-warning mb-3">' +
            '<i class="bi bi-exclamation-triangle-fill me-2"></i>' +
            '<strong>重要提醒：</strong>执行迁移前请先备份数据库！' +
            '</div>';

        html += '<div class="mb-3">' +
            '<span class="badge bg-info me-2">待迁移表: ' + totalTables + '</span>' +
            '<span class="badge bg-primary">待迁移字段: ' + totalFields + '</span>' +
            '</div>';

        html += '<div class="table-responsive" style="max-height: 300px; overflow-y: auto;">' +
            '<table class="table table-sm table-hover">' +
            '<thead class="table-light sticky-top">' +
            '<tr><th>表名</th><th>字段名</th><th>数据库字段</th><th>类型</th></tr>' +
            '</thead><tbody>';

        differences.forEach(function(diff) {
            html += '<tr>' +
                '<td><code>' + diff.table + '</code></td>' +
                '<td>' + diff.field + '</td>' +
                '<td><code>' + diff.db_field + '</code></td>' +
                '<td><small>' + diff.sql_type + '</small></td>' +
                '</tr>';
        });

        html += '</tbody></table></div>';

        if (dom.migrateDiffBody) {
            dom.migrateDiffBody.innerHTML = html;
        }

        var modal = new bootstrap.Modal(dom.migrateDialog);
        modal.show();
    }

    async function executeMigration() {
        if (!state.diffData || !state.diffData.differences || state.diffData.differences.length === 0) {
            alert('没有待迁移的数据');
            return;
        }

        var confirmDialog = bootstrap.Modal.getInstance(dom.migrateDialog);
        if (confirmDialog) confirmDialog.hide();

        var progressModal = new bootstrap.Modal(dom.migrateProgress);
        progressModal.show();

        updateProgress(10, '正在执行迁移...');

        try {
            // OM 窗口（20 分钟 TTL）可能在浏览 diff 期间过期，执行前再确认一次
            if (!await ensureOmAuth()) {
                progressModal.hide();
                return;
            }
            var response = await omFetch(API.execute, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json'
                },
                body: JSON.stringify({
                    tables: [],
                    force: false
                })
            });

            var result = await response.json();

            updateProgress(100, '迁移完成');

            setTimeout(function() {
                progressModal.hide();
                showResultSummary(result);
                // 后端已在迁移后重算并缓存漂移报告，此处重新拉取以立即更新/隐藏徽标
                checkDriftBadge();
            }, 500);

        } catch (e) {
            updateProgress(100, '迁移失败');
            setTimeout(function() {
                progressModal.hide();
                alert('迁移失败: ' + (e.message || e));
            }, 500);
        }
    }

    function updateProgress(percent, text) {
        if (dom.migrateProgressBar) {
            dom.migrateProgressBar.style.width = percent + '%';
            dom.migrateProgressBar.setAttribute('aria-valuenow', percent);
        }
        if (dom.migrateProgressText) {
            dom.migrateProgressText.textContent = text;
        }
    }

    function showResultSummary(result) {
        var data = result.data || {};
        var version = data.version || 'N/A';
        var applied = data.applied_count || 0;
        var failed = data.failed_count || 0;
        var changes = data.changes || [];

        var html = '<div class="mb-3">' +
            '<span class="badge bg-secondary me-2">版本: ' + version + '</span>' +
            '<span class="badge bg-success me-2">成功: ' + applied + '</span>' +
            '<span class="badge bg-danger">失败: ' + failed + '</span>' +
            '</div>';

        if (changes.length > 0) {
            html += '<div class="table-responsive" style="max-height: 300px; overflow-y: auto;">' +
                '<table class="table table-sm">' +
                '<thead class="table-light sticky-top">' +
                '<tr><th>表名</th><th>字段</th><th>状态</th></tr>' +
                '</thead><tbody>';

            changes.forEach(function(change) {
                var statusIcon = change.success
                    ? '<i class="bi bi-check-circle text-success"></i>'
                    : '<i class="bi bi-x-circle text-danger"></i>';
                html += '<tr>' +
                    '<td><code>' + change.table + '</code></td>' +
                    '<td>' + change.db_field + '</td>' +
                    '<td>' + statusIcon + '</td>' +
                    '</tr>';
            });

            html += '</tbody></table></div>';
        }

        if (dom.migrateResultBody) {
            dom.migrateResultBody.innerHTML = html;
        }

        var resultModal = new bootstrap.Modal(dom.migrateResult);
        resultModal.show();
    }

    function renderDriftBadge(report) {
        if (!dom.migrateDriftBadge) return;

        var count = report && report.total_fields ? parseInt(report.total_fields, 10) : 0;

        if (report && report.status === 'drift' && count > 0) {
            var tableCount = report.total_tables || 0;
            dom.migrateDriftBadge.textContent = count + ' 项待迁移';
            dom.migrateDriftBadge.title = 'MDS 数据表结构存在漂移：' + tableCount +
                ' 张表共 ' + count + ' 项待迁移。点击校验权限并查看详情';
            dom.migrateDriftBadge.style.display = 'inline-block';
        } else {
            // ok / error / skipped / 无差异时一律隐藏，避免误报打扰
            dom.migrateDriftBadge.style.display = 'none';
            dom.migrateDriftBadge.textContent = '';
            dom.migrateDriftBadge.removeAttribute('title');
        }
    }

    async function checkDriftBadge() {
        // 未登录不发请求：徽标仅为提示通道，登录后 reload 会重新拉取
        if (!DbAdminAuth.getToken()) return;
        try {
            var response = await fetch(API.driftStatus, {
                method: 'GET',
                headers: { 'Accept': 'application/json' }
            });
            if (!response.ok) return;

            var result = await response.json();
            if (result && result.success && result.data) {
                renderDriftBadge(result.data);
            }
        } catch (e) {
            // 徽标仅为提示通道，请求失败时静默，不影响 MDS 页面主流程
        }
    }

    function init() {
        cacheDOM();
        bindEvents();
        // 不 await：徽标拉取不得阻塞页面初始化
        checkDriftBadge();
    }

    return {
        init: init,
        refreshDriftBadge: checkDriftBadge
    };
})();
