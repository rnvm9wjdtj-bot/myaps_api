var GlobalOpsController = (function() {
    var MODULE_ORDER = [
        { key: 't_material', name: '物料', icon: 'bi-box-seam' },
        { key: 't_mat_ver', name: '产线版本', icon: 'bi-tags' },
        { key: 't_workcenter', name: '工作中心', icon: 'bi-building-gear' },
        { key: 't_mat_wc', name: '工艺路线', icon: 'bi-tools' },
        { key: 't_mat_wc_bom', name: 'BOM', icon: 'bi-diagram-3' },
        { key: 't_mold', name: '模具', icon: 'bi-device-ssd' },
        { key: 't_mat_wc_mold', name: '机台模具', icon: 'bi-gear-wide-connected' }
    ];

    var STATUS_ICONS = {
        pending: '<i class="bi bi-circle text-secondary"></i>',
        processing: '<i class="bi bi-arrow-repeat spin-animation text-primary"></i>',
        success: '<i class="bi bi-check-circle text-success"></i>',
        failed: '<i class="bi bi-x-circle text-danger"></i>',
        warning: '<i class="bi bi-exclamation-triangle text-warning"></i>'
    };

    var state = {
        operationType: null,
        moduleStats: {},
        executionResults: {},
        isExecuting: true,
        startTime: null,
        reloadTimer: null,
        cancelled: false,
        // 续推护栏：各模块连续无进展的续推次数 / 续推前成功数快照
        stallCount: {},
        progressBeforeResume: {}
    };

    var dom = {};

    function cacheDOM() {
        dom.globalValidateBtn = document.getElementById('globalValidateBtn');
        dom.globalSyncBtn = document.getElementById('globalSyncBtn');
        dom.globalOpsDialog = document.getElementById('globalOpsDialog');
        dom.globalOpsDialogTitle = document.getElementById('globalOpsDialogTitle');
        dom.globalOpsDesc = document.getElementById('globalOpsDesc');
        dom.dependencyFlow = document.getElementById('dependencyFlow');
        dom.moduleListBody = document.getElementById('moduleListBody');
        dom.totalPending = document.getElementById('totalPending');
        dom.confirmGlobalOps = document.getElementById('confirmGlobalOps');
        dom.globalOpsProgress = document.getElementById('globalOpsProgress');
        dom.progressIcon = document.getElementById('progressIcon');
        dom.progressTitle = document.getElementById('progressTitle');
        dom.overallProgress = document.getElementById('overallProgress');
        dom.moduleStatusCards = document.getElementById('moduleStatusCards');
        dom.execLog = document.getElementById('execLog');
        dom.summaryReport = document.getElementById('summaryReport');
        dom.totalSuccess = document.getElementById('totalSuccess');
        dom.totalFailed = document.getElementById('totalFailed');
        dom.totalTime = document.getElementById('totalTime');
        dom.detailResultBody = document.getElementById('detailResultBody');
        dom.cancelExecutionBtn = document.getElementById('cancelExecutionBtn');
        dom.viewDetailBtn = document.getElementById('viewDetailBtn');
        dom.closeProgressBtn = document.getElementById('closeProgressBtn');
    }

    function bindEvents() {
        if (dom.globalValidateBtn) {
            dom.globalValidateBtn.addEventListener('click', function() {
                handleOperationStart('validate');
            });
        }
        if (dom.globalSyncBtn) {
            dom.globalSyncBtn.addEventListener('click', function() {
                handleOperationStart('sync');
            });
        }
        if (dom.confirmGlobalOps) {
            dom.confirmGlobalOps.addEventListener('click', handleConfirm);
        }
        if (dom.cancelExecutionBtn) {
            dom.cancelExecutionBtn.addEventListener('click', handleCancelExecution);
        }
        if (dom.viewDetailBtn) {
            dom.viewDetailBtn.addEventListener('click', function() {
                window.location.reload();
            });
        }
        if (dom.closeProgressBtn) {
            dom.closeProgressBtn.addEventListener('click', function() {
                if (state.reloadTimer) {
                    clearInterval(state.reloadTimer);
                    state.reloadTimer = null;
                }
                if (dom.progressTitle) dom.progressTitle.textContent = '执行完成';
            });
        }
    }

    function handleOperationStart(type) {
        state.operationType = type;
        state.moduleStats = {};
        
        var title = type === 'validate' ? '校验全部模块' : '推送全部模块';
        var desc = type === 'validate' 
            ? '校验操作将按依赖顺序检查所有模块数据的完整性和正确性' 
            : '推送操作将按依赖顺序将校验通过的数据同步到正式表';
        
        if (dom.globalOpsDialogTitle) dom.globalOpsDialogTitle.textContent = title;
        if (dom.globalOpsDesc) dom.globalOpsDesc.textContent = desc;
        
        renderDependencyFlow();
        loadModuleStats();
        
        var modal = new bootstrap.Modal(dom.globalOpsDialog);
        modal.show();
    }

    function renderDependencyFlow() {
        var flow = MODULE_ORDER.map(function(m, i) {
            return '<span class="badge bg-light text-dark me-1">' + m.name + '</span>' +
                   (i < MODULE_ORDER.length - 1 ? '<i class="bi bi-arrow-right text-muted me-1"></i>' : '');
        }).join('');
        if (dom.dependencyFlow) dom.dependencyFlow.innerHTML = flow;
    }

    function loadModuleStats() {
        if (dom.moduleListBody) {
            dom.moduleListBody.innerHTML = '<tr><td colspan="3" class="text-center text-muted">加载中...</td></tr>';
        }
        
        fetch('/api/mds/index-stats')
            .then(function(res) { return res.json(); })
            .then(function(data) {
                if (data.success === 1) {
                    data.data.forEach(function(item) {
                        state.moduleStats[item.table] = item;
                    });
                }
                renderModuleList();
            })
            .catch(function() {
                renderModuleList();
            });
    }

    function renderModuleList() {
        var totalPending = 0;
        var html = '';
        
        MODULE_ORDER.forEach(function(m, i) {
            var tableKey = m.key + '_staging';
            var stats = state.moduleStats[tableKey] || {};
            var pending = stats.pending || 0;
            totalPending += pending;
            
            html += '<tr>' +
                '<td>' + (i + 1) + '</td>' +
                '<td><i class="bi ' + m.icon + ' me-2"></i>' + m.name + '</td>' +
                '<td class="text-center">' + pending + '</td>' +
                '</tr>';
        });
        
        if (dom.moduleListBody) dom.moduleListBody.innerHTML = html;
        if (dom.totalPending) dom.totalPending.textContent = totalPending;
    }

    function handleConfirm() {
        bootstrap.Modal.getInstance(dom.globalOpsDialog).hide();
        initProgressUI();
        
        var modal = new bootstrap.Modal(dom.globalOpsProgress);
        modal.show();
        
        setTimeout(executeOperation, 500);
    }

    function initProgressUI() {
        state.executionResults = {};
        state.isExecuting = true;
        state.startTime = Date.now();
        state.cancelled = false;
        if (state.reloadTimer) {
            clearInterval(state.reloadTimer);
            state.reloadTimer = null;
        }
        
        if (dom.progressIcon) dom.progressIcon.className = 'bi bi-hourglass-split';
        if (dom.progressTitle) dom.progressTitle.textContent = '执行中...';
        if (dom.overallProgress) {
            dom.overallProgress.style.width = '0%';
            dom.overallProgress.textContent = '0%';
        }
        if (dom.execLog) dom.execLog.innerHTML = '';
        if (dom.summaryReport) dom.summaryReport.style.display = 'none';
        
        if (dom.cancelExecutionBtn) dom.cancelExecutionBtn.classList.remove('d-none');
        if (dom.viewDetailBtn) dom.viewDetailBtn.classList.add('d-none');
        if (dom.closeProgressBtn) dom.closeProgressBtn.classList.add('d-none');
        
        var cardsHtml = MODULE_ORDER.map(function(m) {
            return '<div class="col-12 col-sm-6 col-md-4">' +
                '<div class="card" id="card-' + m.key + '">' +
                '<div class="card-body text-center py-2">' +
                '<div>' + STATUS_ICONS.pending + ' <strong>' + m.name + '</strong></div>' +
                '<small class="text-muted" id="card-status-' + m.key + '">等待中</small>' +
                '</div></div></div>';
        }).join('');
        if (dom.moduleStatusCards) dom.moduleStatusCards.innerHTML = cardsHtml;
    }

    async function executeOperation(resumeKeys) {
        var apiEndpoint = state.operationType === 'validate' 
            ? '/api/mds/validate_all' 
            : '/api/mds/sync_all';

        var isResume = !!(resumeKeys && resumeKeys.length);
        var modules = isResume
            ? MODULE_ORDER.filter(function(m) { return resumeKeys.indexOf(m.key) >= 0; })
            : MODULE_ORDER;

        // 续推重入时复位进度展示并重新计时（正常入口由 initProgressUI 负责）
        if (dom.progressIcon) dom.progressIcon.className = 'bi bi-hourglass-split';
        if (dom.progressTitle) dom.progressTitle.textContent = '执行中...';
        if (dom.execLog) dom.execLog.innerHTML = '';
        if (dom.summaryReport) dom.summaryReport.style.display = 'none';
        if (isResume) {
            state.startTime = Date.now();
            if (dom.overallProgress) {
                dom.overallProgress.style.width = '0%';
                dom.overallProgress.textContent = '0%';
            }
            // 记录续推前各模块成功数，用于判断本轮续推是否取得同步进展
            state.progressBeforeResume = {};
            modules.forEach(function(m) {
                var prev = state.executionResults[m.key];
                state.progressBeforeResume[m.key] = prev ? (prev.success || 0) : 0;
            });
        } else {
            // 全新执行：重置续推停滞计数
            state.stallCount = {};
        }

        for (var i = 0; i < modules.length; i++) {
            if (!state.isExecuting) break;
            
            var m = modules[i];
            updateModuleStatus(m.key, 'processing');
            addLog('开始处理: ' + m.name, 'info');
            
            try {
                var url = apiEndpoint + '?table_name=' + encodeURIComponent(m.key);
                var response = await fetch(url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' }
                });
                
                var result = await response.json();
                
                if (result.success === 1) {
                    var stats = result.data[m.key] || {};
                    var isValidate = state.operationType === 'validate';
                    var successCount = isValidate 
                        ? (stats.relation_pass || 0) 
                        : (stats.synced || 0);
                    var failedCount = isValidate
                        ? ((stats.relation_error || 0) + (stats.compliance_error || 0))
                        : ((stats.failed || 0) + (stats.dedup || 0));
                    
                    state.executionResults[m.key] = {
                        success: successCount,
                        failed: failedCount,
                        status: 'success',
                        incomplete: !!stats.incomplete
                    };

                    if (stats.incomplete) {
                        updateModuleStatus(m.key, 'warning', successCount, failedCount);
                        addLog(m.name + ' 未完成（受单次处理预算限制），可再次执行', 'warning');
                    } else {
                        updateModuleStatus(m.key, 'success', successCount, failedCount);
                        addLog(m.name + ' 完成: 成功 ' + successCount + ', 失败 ' + failedCount, 'success');
                    }
                } else {
                    throw new Error(result.message || '执行失败');
                }
            } catch (error) {
                state.executionResults[m.key] = {
                    success: 0,
                    failed: 0,
                    status: 'failed',
                    error: error.message
                };
                updateModuleStatus(m.key, 'failed');
                addLog(m.name + ' 失败: ' + error.message, 'danger');
            }
            
            updateOverallProgress(i + 1, modules.length);
        }
        
        showSummaryReport();
    }

    function updateModuleStatus(moduleKey, status, success, failed) {
        var card = document.getElementById('card-' + moduleKey);
        var statusEl = document.getElementById('card-status-' + moduleKey);

        if (card) {
            card.classList.remove('border-primary', 'border-success', 'border-danger', 'border-warning');
            if (status === 'processing') card.classList.add('border-primary');
            if (status === 'success') card.classList.add('border-success');
            if (status === 'failed') card.classList.add('border-danger');
            if (status === 'warning') card.classList.add('border-warning');
        }

        if (statusEl) {
            var icon = STATUS_ICONS[status] || STATUS_ICONS.pending;
            if (status === 'processing') {
                statusEl.innerHTML = icon + ' 处理中...';
            } else if (status === 'success') {
                statusEl.innerHTML = icon + ' 成功:' + (success || 0) + ' 失败:' + (failed || 0);
            } else if (status === 'warning') {
                statusEl.innerHTML = icon + ' 成功:' + (success || 0) + ' 失败:' + (failed || 0) + ' <span class="text-warning">未完成</span>';
            } else if (status === 'failed') {
                statusEl.innerHTML = icon + ' 失败';
            }
        }
    }

    function updateOverallProgress(completed, total) {
        var percent = Math.round((completed / total) * 100);
        if (dom.overallProgress) {
            dom.overallProgress.style.width = percent + '%';
            dom.overallProgress.textContent = percent + '%';
        }
    }

    function addLog(message, type) {
        var time = new Date().toLocaleTimeString();
        var colorClass = {
            info: 'text-info',
            success: 'text-success',
            warning: 'text-warning',
            danger: 'text-danger'
        }[type] || 'text-light';
        
        var logEntry = '<div class="' + colorClass + '">[' + time + '] ' + message + '</div>';
        if (dom.execLog) {
            dom.execLog.innerHTML += logEntry;
            dom.execLog.scrollTop = dom.execLog.scrollHeight;
        }
    }

    function showSummaryReport() {
        var totalTime = ((Date.now() - state.startTime) / 1000).toFixed(1);
        var totalSuccess = 0;
        var totalFailed = 0;
        
        var detailHtml = '';
        MODULE_ORDER.forEach(function(m) {
            var result = state.executionResults[m.key] || {};
            totalSuccess += result.success || 0;
            totalFailed += result.failed || 0;

            var statusIcon;
            if (result.status !== 'success') {
                statusIcon = '<i class="bi bi-x-circle text-danger"></i>';
            } else if (result.incomplete) {
                statusIcon = '<i class="bi bi-exclamation-triangle text-warning"></i>';
            } else {
                statusIcon = '<i class="bi bi-check-circle text-success"></i>';
            }

            detailHtml += '<tr>' +
                '<td>' + m.name + '</td>' +
                '<td>' + (result.success || 0) + '</td>' +
                '<td>' + (result.failed || 0) + '</td>' +
                '<td>' + statusIcon + '</td>' +
                '</tr>';
        });
        
        if (dom.totalSuccess) dom.totalSuccess.textContent = totalSuccess;
        if (dom.totalFailed) dom.totalFailed.textContent = totalFailed;
        if (dom.totalTime) dom.totalTime.textContent = totalTime + 's';
        if (dom.detailResultBody) dom.detailResultBody.innerHTML = detailHtml;
        
        var incompleteModules = [];
        MODULE_ORDER.forEach(function(m) {
            var result = state.executionResults[m.key] || {};
            if (result.incomplete) {
                incompleteModules.push(m);
            }
        });

        if (dom.summaryReport) dom.summaryReport.style.display = 'block';

        if (dom.cancelExecutionBtn) dom.cancelExecutionBtn.classList.add('d-none');
        if (dom.viewDetailBtn) dom.viewDetailBtn.classList.remove('d-none');
        if (dom.closeProgressBtn) dom.closeProgressBtn.classList.remove('d-none');

        if (state.cancelled) {
            if (dom.progressIcon) dom.progressIcon.className = 'bi bi-slash-circle text-secondary';
            if (dom.progressTitle) dom.progressTitle.textContent = '已取消执行';
            return;
        }

        if (incompleteModules.length > 0) {
            // 存在未推完/未校验完的模块：先按"是否有同步进展"分流，再决定自动续推或人工介入
            var stalledModules = [];
            var retryModules = [];
            incompleteModules.forEach(function(m) {
                var result = state.executionResults[m.key] || {};
                var before = state.progressBeforeResume[m.key];
                // 续推后成功数无增长，视为本轮无同步进展（仅有失败/跳过）
                var stalled = before !== undefined && (result.success || 0) <= before;
                if (stalled) {
                    state.stallCount[m.key] = (state.stallCount[m.key] || 0) + 1;
                } else {
                    state.stallCount[m.key] = 0;
                }
                if ((state.stallCount[m.key] || 0) >= 2) {
                    stalledModules.push(m);
                } else {
                    retryModules.push(m);
                }
            });

            stalledModules.forEach(function(m) {
                addLog(m.name + ' 连续多次续推无同步进展，已停止自动续推，请人工检查失败原因', 'danger');
            });

            var actionText = state.operationType === 'sync' ? '推送' : '校验';

            if (retryModules.length > 0) {
                // 醒目提示并询问是否立即续推，不做自动刷新
                if (dom.progressIcon) dom.progressIcon.className = 'bi bi-exclamation-triangle text-warning';
                if (dom.progressTitle) dom.progressTitle.textContent = '执行完成，部分模块未处理完';
                var retry = confirm(
                    '以下模块因单次处理预算限制，本次未' + actionText + '完：\n\n' +
                    retryModules.map(function(m) { return m.name; }).join('、') + '\n\n' +
                    '点击"确定"立即再次执行，续推剩余数据；点击"取消"稍后手动执行。'
                );
                if (retry) {
                    executeOperation(retryModules.map(function(m) { return m.key; }));
                }
            } else {
                // 全部停滞：不弹窗、不自动刷新，等待人工处理
                if (dom.progressIcon) dom.progressIcon.className = 'bi bi-exclamation-triangle text-warning';
                if (dom.progressTitle) dom.progressTitle.textContent = '执行完成，部分模块需人工介入';
            }
        } else {
            if (dom.progressIcon) dom.progressIcon.className = 'bi bi-check-circle text-success';
            if (dom.progressTitle) dom.progressTitle.textContent = '执行完成';
            startAutoReload();
        }
    }
    
    function startAutoReload() {
        var seconds = 3;
        if (dom.progressTitle) dom.progressTitle.textContent = '执行完成，' + seconds + ' 秒后自动刷新...';
        state.reloadTimer = setInterval(function() {
            seconds--;
            if (seconds <= 0) {
                clearInterval(state.reloadTimer);
                state.reloadTimer = null;
                window.location.reload();
                return;
            }
            if (dom.progressTitle) dom.progressTitle.textContent = '执行完成，' + seconds + ' 秒后自动刷新...';
        }, 1000);
    }

    function handleCancelExecution() {
        if (confirm('确定要取消执行吗？已处理的模块将保留结果。')) {
            state.isExecuting = false;
            state.cancelled = true;
            addLog('用户取消执行', 'warning');
        }
    }

    function init() {
        cacheDOM();
        bindEvents();
    }

    return { init: init };
})();

document.addEventListener('DOMContentLoaded', function() {
    GlobalOpsController.init();
});
