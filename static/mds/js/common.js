/**
 * @file common.js
 * @description 公共函数库 - 工具函数、状态定义、通用UI操作
 * @author Frontend Team
 * @version 1.1.0
 * @date 2026-05-14
 */

const API_BASE = '/api/mds';

/**
 * 缓冲表状态枚举定义
 * @enum {Object}
 * 
 * 支持国际化：label属性改为getter动态翻译
 */
const STAGING_STATUS = {
    PENDING: {
        value: 'pending',
        labelKey: 'mds.status.pending',
        colorClass: 'text-warning',
        bgClass: 'bg-warning',
        badgeClass: 'status-badge status-badge-pending',
        icon: 'clock',
        get label() {
            return typeof i18n !== 'undefined' ? 
                i18n.t(this.labelKey) : '待处理';
        }
    },
    COMPLIANCE_PASS: {
        value: 'compliance_pass',
        labelKey: 'mds.status.compliancePass',
        colorClass: 'text-info',
        bgClass: 'bg-info',
        badgeClass: 'status-badge status-badge-compliance_pass',
        icon: 'check-circle',
        get label() {
            return typeof i18n !== 'undefined' ? 
                i18n.t(this.labelKey) : '初检通过';
        }
    },
    COMPLIANCE_ERROR: {
        value: 'compliance_error',
        labelKey: 'mds.status.complianceError',
        colorClass: 'text-danger',
        bgClass: 'bg-danger',
        badgeClass: 'status-badge status-badge-compliance_error',
        icon: 'x-circle',
        get label() {
            return typeof i18n !== 'undefined' ? 
                i18n.t(this.labelKey) : '初检错误';
        }
    },
    RELATION_PASS: {
        value: 'relation_pass',
        labelKey: 'mds.status.relationPass',
        colorClass: 'text-success',
        bgClass: 'bg-success',
        badgeClass: 'status-badge status-badge-relation_pass',
        icon: 'link',
        get label() {
            return typeof i18n !== 'undefined' ? 
                i18n.t(this.labelKey) : '联检通过';
        }
    },
    RELATION_ERROR: {
        value: 'relation_error',
        labelKey: 'mds.status.relationError',
        colorClass: 'text-warning',
        bgClass: 'bg-warning',
        badgeClass: 'status-badge status-badge-relation_error',
        icon: 'alert-circle',
        get label() {
            return typeof i18n !== 'undefined' ? 
                i18n.t(this.labelKey) : '联检错误';
        }
    },
    SYNC_ERROR: {
        value: 'sync_error',
        labelKey: 'mds.status.syncError',
        colorClass: 'text-warning',
        bgClass: 'bg-warning',
        badgeClass: 'status-badge status-badge-sync_error',
        icon: 'exclamation-triangle',
        get label() {
            return typeof i18n !== 'undefined' ? 
                i18n.t(this.labelKey) : '推送失败';
        }
    },
    SYNCED: {
        value: 'synced',
        labelKey: 'mds.status.synced',
        colorClass: 'text-info',
        bgClass: 'bg-info',
        badgeClass: 'status-badge status-badge-synced',
        icon: 'send',
        get label() {
            return typeof i18n !== 'undefined' ? 
                i18n.t(this.labelKey) : '已推送';
        }
    }
};

async function callApi(endpoint, method = 'GET', data = null) {
    const options = {
        method: method,
        headers: {
            'Content-Type': 'application/json'
        }
    };
    
    if (data && method !== 'GET') {
        options.body = JSON.stringify(data);
    }
    
    try {
        const response = await fetch(`${API_BASE}${endpoint}`, options);
        const result = await response.json();
        return result;
    } catch (error) {
        console.error('API调用失败:', error);
        return { success: 0, message: error.message };
    }
}

function handleResponse(response, onSuccess, onError) {
    if (response.success === 1) {
        if (onSuccess) onSuccess(response);
    } else {
        if (onError) {
            onError(response);
        } else {
            showMessage(response.message || '操作失败', 'danger');
        }
    }
}

function showMessage(message, type = 'info') {
    const container = document.querySelector('.toast-container') || createToastContainer();
    
    const toast = document.createElement('div');
    toast.className = `toast show align-items-center text-bg-${type} border-0`;
    toast.setAttribute('role', 'alert');
    toast.innerHTML = `
        <div class="d-flex">
            <div class="toast-body">${message}</div>
            <button type="button" class="btn-close btn-close-white me-2 m-auto" onclick="this.parentElement.parentElement.remove()"></button>
        </div>
    `;
    
    container.appendChild(toast);
    
    setTimeout(() => {
        toast.remove();
    }, 5000);
}

function createToastContainer() {
    const container = document.createElement('div');
    container.className = 'toast-container';
    document.body.appendChild(container);
    return container;
}

function formatDate(dateStr, includeSecond = false) {
    if (!dateStr) return '-';
    const date = new Date(dateStr);
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    const hour = String(date.getHours()).padStart(2, '0');
    const minute = String(date.getMinutes()).padStart(2, '0');
    
    if (includeSecond) {
        const second = String(date.getSeconds()).padStart(2, '0');
        return `${year}-${month}-${day} ${hour}:${minute}:${second}`;
    }
    return `${year}-${month}-${day} ${hour}:${minute}`;
}

/**
 * 获取状态配置信息
 * @param {string} status - 状态值
 * @returns {Object} 状态配置对象
 */
function getStatusConfig(status) {
    const statusConfig = STAGING_STATUS[status.toUpperCase()];
    if (statusConfig) {
        return statusConfig;
    }
    
    // 未知状态
    return {
        value: status,
        label: status,
        colorClass: 'text-secondary',
        bgClass: 'bg-secondary',
        badgeClass: 'badge bg-secondary'
    };
}

/**
 * 格式化状态显示
 * @param {string} status - 状态值
 * @returns {string} HTML字符串
 */
function formatStatus(status) {
    const config = getStatusConfig(status);
    return `<span class="badge ${config.badgeClass}">${config.label}</span>`;
}

function showLoading() {
    const overlay = document.createElement('div');
    overlay.className = 'loading-overlay';
    overlay.id = 'loadingOverlay';
    overlay.innerHTML = `
        <div class="spinner-border text-primary" role="status">
            <span class="visually-hidden">加载中...</span>
        </div>
    `;
    document.body.appendChild(overlay);
}

function hideLoading() {
    const overlay = document.getElementById('loadingOverlay');
    if (overlay) overlay.remove();
}

function showProgress(title, total) {
    let progressOverlay = document.getElementById('progressOverlay');
    if (!progressOverlay) {
        progressOverlay = document.createElement('div');
        progressOverlay.id = 'progressOverlay';
        progressOverlay.className = 'progress-overlay';
        progressOverlay.innerHTML = `
            <div class="progress-container">
                <div class="progress-title">${title}</div>
                <div class="progress-bar-wrapper">
                    <div class="progress-bar" style="width: 0%"></div>
                </div>
                <div class="progress-text">0/${total}</div>
            </div>
        `;
        document.body.appendChild(progressOverlay);
    } else {
        progressOverlay.querySelector('.progress-title').textContent = title;
        progressOverlay.querySelector('.progress-text').textContent = `0/${total}`;
        progressOverlay.querySelector('.progress-bar').style.width = '0%';
    }
}

function updateProgress(current, total, text) {
    const progressOverlay = document.getElementById('progressOverlay');
    if (progressOverlay) {
        const percent = Math.min(100, Math.round((current / total) * 100));
        progressOverlay.querySelector('.progress-bar').style.width = percent + '%';
        progressOverlay.querySelector('.progress-text').textContent = text || `${current}/${total}`;
    }
}

function setProgressIndeterminate(isIndeterminate) {
    const progressOverlay = document.getElementById('progressOverlay');
    if (progressOverlay) {
        const progressBar = progressOverlay.querySelector('.progress-bar');
        if (isIndeterminate) {
            progressBar.classList.add('progress-bar-indeterminate');
            progressBar.style.width = '100%';
        } else {
            progressBar.classList.remove('progress-bar-indeterminate');
        }
    }
}

function hideProgress() {
    const progressOverlay = document.getElementById('progressOverlay');
    if (progressOverlay) progressOverlay.remove();
}

function escapeHtml(text) {
    if (text === null || text === undefined) return '';
    return String(text)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function truncateText(text, maxLength = 50) {
    if (!text) return '';
    if (text.length <= maxLength) return text;
    return text.substring(0, maxLength) + '...';
}

async function uploadFile(tableName, file, dedupStrategy = 'overwrite') {
    const formData = new FormData();
    formData.append('file', file);
    
    try {
        const response = await fetch(
            `${API_BASE}/upload/${tableName}?dedup_strategy=${dedupStrategy}`,
            {
                method: 'POST',
                body: formData
            }
        );
        const result = await response.json();
        return result;
    } catch (error) {
        console.error('文件上传失败:', error);
        return { success: 0, message: error.message };
    }
}



/**
 * 获取校验规则文档
 * @param {string} tableKey - 表名
 * @returns {Promise<Object>} 校验规则
 */
async function getValidationRules(tableKey) {
    try {
        const response = await callApi(`/rules/${tableKey}`);
        if (response.success === 1) {
            return response.data;
        }
        return null;
    } catch (error) {
        console.error('获取校验规则失败:', error);
        return null;
    }
}

/**
 * 渲染校验规则HTML - 横版布局
 * @param {Object} rules - 校验规则数据
 * @returns {string} HTML字符串
 */
function renderValidationRulesHtml(rules) {
    if (!rules) {
        return `
            <div class="text-center py-5">
                <i class="bi bi-inbox fs-1 text-muted"></i>
                <p class="mt-3 text-muted">暂无校验规则</p>
            </div>
        `;
    }

    let html = `<div class="validation-rules"><div class="row g-3">`;

    // 必填字段卡片
    if (rules.required_fields && rules.required_fields.length > 0) {
        html += `
            <div class="col-md-4">
                <div class="card rule-card h-100 border-0 shadow-sm">
                    <div class="card-header bg-white border-bottom py-2">
                        <h6 class="mb-0 d-flex align-items-center text-primary">
                            <i class="bi bi-asterisk me-2"></i>
                            <span class="fw-bold">必填字段</span>
                            <span class="ms-auto badge bg-primary bg-opacity-10 text-primary rounded-pill">${rules.required_fields.length}</span>
                        </h6>
                    </div>
                    <div class="card-body py-2" style="max-height: 500px; overflow-y: auto;">
        `;
        rules.required_fields.forEach(field => {
            html += `
                <div class="d-flex align-items-center py-1 border-bottom border-light">
                    <span class="text-primary fw-semibold me-2" style="min-width: 80px;">${escapeHtml(field.field)}</span>
                    <span class="text-muted small">${escapeHtml(field.description)}</span>
                </div>
            `;
        });
        html += `</div></div></div>`;
    }

    // 枚举字段卡片
    if (rules.enum_fields && rules.enum_fields.length > 0) {
        html += `
            <div class="col-md-4">
                <div class="card rule-card h-100 border-0 shadow-sm">
                    <div class="card-header bg-white border-bottom py-2">
                        <h6 class="mb-0 d-flex align-items-center text-info">
                            <i class="bi bi-list-check me-2"></i>
                            <span class="fw-bold">枚举字段</span>
                            <span class="ms-auto badge bg-info bg-opacity-10 text-info rounded-pill">${rules.enum_fields.length}</span>
                        </h6>
                    </div>
                    <div class="card-body py-2" style="max-height: 500px; overflow-y: auto;">
        `;
        rules.enum_fields.forEach(field => {
            const allowedValues = Array.isArray(field.allowed_values) 
                ? field.allowed_values.map(v => `<span class="badge bg-info bg-opacity-10 text-info me-1">${escapeHtml(v)}</span>`).join(' ') 
                : '';
            html += `
                <div class="py-2 border-bottom border-light">
                    <div class="fw-semibold text-info">${escapeHtml(field.field)}</div>
                    <div class="text-muted small mb-1">${escapeHtml(field.description)}</div>
                    <div class="d-flex flex-wrap">${allowedValues}</div>
                </div>
            `;
        });
        html += `</div></div></div>`;
    }

    // 业务规则卡片（框架内置）
    if (rules.business_rules && rules.business_rules.length > 0) {
        html += `
            <div class="col-md-4">
                <div class="card rule-card h-100 border-0 shadow-sm">
                    <div class="card-header bg-white border-bottom py-2">
                        <h6 class="mb-0 d-flex align-items-center text-purple">
                            <i class="bi bi-lightning-charge-fill me-2"></i>
                            <span class="fw-bold">业务规则</span>
                            <span class="ms-auto badge bg-purple bg-opacity-10 text-purple rounded-pill">${rules.business_rules.length}</span>
                        </h6>
                    </div>
                    <div class="card-body py-2" style="max-height: 500px; overflow-y: auto;">
        `;
        rules.business_rules.forEach((rule, idx) => {
            html += `
                <div class="py-2 border-bottom border-light">
                    <div class="fw-bold text-purple">${rule.name ? escapeHtml(rule.name) : `规则 ${idx+1}`}</div>
                    ${rule.description ? `<div class="text-muted small">${escapeHtml(rule.description)}</div>` : ''}
                </div>
            `;
        });
        html += `</div></div></div>`;
    }

    // 租户自定义业务规则卡片（与框架规则分区展示）
    if (rules.tenant_business_rules && rules.tenant_business_rules.length > 0) {
        html += `
            <div class="col-md-4">
                <div class="card rule-card h-100 border-0 shadow-sm" style="border-color:#ff9300 !important;">
                    <div class="card-header bg-white border-bottom py-2" style="border-bottom-color:#ff9300 !important;">
                        <h6 class="mb-0 d-flex align-items-center" style="color:#ff9300;">
                            <i class="bi bi-person-badge me-2"></i>
                            <span class="fw-bold">租户自定义规则</span>
                            <span class="ms-auto badge rounded-pill" style="background-color:#ff93001a;color:#ff9300;">${rules.tenant_business_rules.length}</span>
                        </h6>
                    </div>
                    <div class="card-body py-2" style="max-height: 500px; overflow-y: auto;">
        `;
        rules.tenant_business_rules.forEach((rule, idx) => {
            const originTag = rule.tenant_origin
                ? `<span class="badge rounded-pill ms-1" style="background-color:#ff93001a;color:#ff9300;font-size:0.65rem;">${escapeHtml(rule.tenant_origin)}</span>`
                : '';
            html += `
                <div class="py-2 border-bottom border-light">
                    <div class="fw-bold" style="color:#ff9300;">${rule.name ? escapeHtml(rule.name) : `规则 ${idx+1}`}${originTag}</div>
                    ${rule.description ? `<div class="text-muted small">${escapeHtml(rule.description)}</div>` : ''}
                </div>
            `;
        });
        html += `</div></div></div>`;
    }

    html += `</div></div>`;

    // 其他规则（数值范围、长度限制、外键约束）保持垂直布局在下方
    let otherRulesHtml = '<div class="validation-rules mt-3">';
    
    // 数值范围卡片
    if (rules.range_fields && rules.range_fields.length > 0) {
        otherRulesHtml += `
            <div class="card rule-card mb-3 border-0 shadow-sm">
                <div class="card-header bg-white border-bottom py-2">
                    <h6 class="mb-0 d-flex align-items-center text-warning">
                        <i class="bi bi-rulers me-2"></i>
                        <span class="fw-bold">数值范围</span>
                        <span class="ms-auto badge bg-warning bg-opacity-10 text-warning rounded-pill">${rules.range_fields.length}</span>
                    </h6>
                </div>
                <div class="card-body py-2">
        `;
        rules.range_fields.forEach(field => {
            let constraints = [];
            if (field.ge !== null && field.ge !== undefined) constraints.push(`≥ ${field.ge}`);
            if (field.gt !== null && field.gt !== undefined) constraints.push(`> ${field.gt}`);
            if (field.le !== null && field.le !== undefined) constraints.push(`≤ ${field.le}`);
            if (field.lt !== null && field.lt !== undefined) constraints.push(`< ${field.lt}`);
            
            otherRulesHtml += `
                <div class="d-flex align-items-center py-1 border-bottom border-light">
                    <span class="text-warning fw-semibold me-2" style="min-width: 80px;">${escapeHtml(field.field)}</span>
                    <span class="text-muted small me-2">${escapeHtml(field.description)}</span>
                    <span class="small">${constraints.join(' · ')}</span>
                </div>
            `;
        });
        otherRulesHtml += `</div></div>`;
    }

    // 长度限制卡片
    if (rules.max_length_fields && rules.max_length_fields.length > 0) {
        otherRulesHtml += `
            <div class="card rule-card mb-3 border-0 shadow-sm">
                <div class="card-header bg-white border-bottom py-2">
                    <h6 class="mb-0 d-flex align-items-center text-success">
                        <i class="bi bi-text-paragraph me-2"></i>
                        <span class="fw-bold">长度限制</span>
                        <span class="ms-auto badge bg-success bg-opacity-10 text-success rounded-pill">${rules.max_length_fields.length}</span>
                    </h6>
                </div>
                <div class="card-body py-2">
        `;
        rules.max_length_fields.forEach(field => {
            otherRulesHtml += `
                <div class="d-flex align-items-center py-1 border-bottom border-light">
                    <span class="text-success fw-semibold me-2" style="min-width: 80px;">${escapeHtml(field.field)}</span>
                    <span class="text-muted small">${escapeHtml(field.description)} · 最大 ${field.max_length} 字符</span>
                </div>
            `;
        });
        otherRulesHtml += `</div></div>`;
    }

    // 外键约束卡片
    if (rules.foreign_keys && rules.foreign_keys.length > 0) {
        otherRulesHtml += `
            <div class="card rule-card border-0 shadow-sm">
                <div class="card-header bg-white border-bottom py-2">
                    <h6 class="mb-0 d-flex align-items-center text-secondary">
                        <i class="bi bi-link-45deg me-2"></i>
                        <span class="fw-bold">外键约束</span>
                        <span class="ms-auto badge bg-secondary bg-opacity-10 text-secondary rounded-pill">${rules.foreign_keys.length}</span>
                    </h6>
                </div>
                <div class="card-body py-2">
        `;
        rules.foreign_keys.forEach(field => {
            otherRulesHtml += `
                <div class="d-flex align-items-center py-1 border-bottom border-light">
                    <span class="text-secondary fw-semibold me-2" style="min-width: 80px;">${escapeHtml(field.field)}</span>
                    <span class="text-muted small">${escapeHtml(field.description)}</span>
                </div>
            `;
        });
        otherRulesHtml += `</div></div>`;
    }

    otherRulesHtml += `</div>`;

    // 合并两部分HTML
    if (otherRulesHtml.includes('rule-card')) {
        html += otherRulesHtml;
    }

    return html;
}

/**
 * 显示校验规则弹窗
 * @param {string} tableKey - 表名
 * @param {string} tableName - 显示名称
 */
async function showValidationRulesModal(tableKey, tableName) {
    try {
        const rules = await getValidationRules(tableKey);
        
        const modalTitle = typeof i18n !== 'undefined' ? 
            `${tableName || tableKey} ${i18n.t('mds.validation.rulesTitle')}` : 
            `${tableName || tableKey} 校验规则`;
        const loadingText = typeof i18n !== 'undefined' ? i18n.t('mds.other.loading') : '加载中...';
        const closeText = typeof i18n !== 'undefined' ? i18n.t('mds.modal.close') : '关闭';
        
        modalManager.register('validationRules', {
            id: 'validationRulesModal',
            title: modalTitle,
            size: 'xl',
            body: (data) => {
                if (!data.rules) {
                    return `<div class="text-center py-4"><div class="spinner-border text-primary"></div><p class="mt-2 text-muted">${loadingText}</p></div>`;
                }
                return renderValidationRulesHtml(data.rules);
            },
            footer: `<button type="button" class="btn btn-primary" data-bs-dismiss="modal">${closeText}</button>`,
            onOpen: (data, modalElement) => {
                if (data.rules) {
                    const bodyEl = modalElement.querySelector('#validationRulesModal_body');
                    bodyEl.innerHTML = renderValidationRulesHtml(data.rules);
                    
                    const dialog = modalElement.querySelector('.modal-dialog');
                    if (dialog) {
                        dialog.style.maxWidth = '95%';
                        dialog.style.margin = '1rem auto';
                    }
                    
                    const content = modalElement.querySelector('.modal-content');
                    if (content) {
                        content.style.maxHeight = '90vh';
                    }
                }
            }
        });
        
        modalManager.open('validationRules', { rules });
    } catch (error) {
        console.error('显示校验规则失败:', error);
        const errorMsg = typeof i18n !== 'undefined' ? i18n.t('mds.error.loadFailed') : '加载校验规则失败';
        showMessage(errorMsg, 'danger');
    }
}

/**
 * 错误码常量定义
 */
const ERROR_CODES = {
    DUPLICATE_KEY: 'DUPLICATE_KEY',
    INVALID_FORMAT: 'INVALID_FORMAT',
    FOREIGN_KEY_VIOLATION: 'FOREIGN_KEY_VIOLATION',
    VALIDATION_FAILED: 'VALIDATION_FAILED',
    QUERY_FAILED: 'QUERY_FAILED',
    UPLOAD_FAILED: 'UPLOAD_FAILED',
    TIMEOUT: 'TIMEOUT',
    NO_PERMISSION: 'NO_PERMISSION',
    INVALID_DATA: 'INVALID_DATA'
};

/**
 * 错误码到翻译键的映射表
 */
const ERROR_CODE_MAP = {
    DUPLICATE_KEY: 'mds.error.duplicateKey',
    INVALID_FORMAT: 'mds.error.invalidData',
    FOREIGN_KEY_VIOLATION: 'mds.error.foreignKeyViolation',
    VALIDATION_FAILED: 'mds.error.validationFailed',
    QUERY_FAILED: 'mds.error.queryFailed',
    UPLOAD_FAILED: 'mds.error.uploadFailed',
    TIMEOUT: 'mds.error.timeout',
    NO_PERMISSION: 'mds.error.noPermission',
    INVALID_DATA: 'mds.error.invalidData'
};

/**
 * 翻译后端错误消息
 * @param {Object} response - API响应对象
 * @returns {string} 翻译后的错误消息
 */
function translateError(response) {
    if (!response || !response.error) {
        return response?.message || 'Unknown error';
    }
    
    const { code, params = {} } = response.error;
    const errorKey = ERROR_CODE_MAP[code] || `mds.error.${code}`;
    
    if (typeof i18n !== 'undefined') {
        const translated = i18n.t(errorKey, params);
        if (translated !== errorKey) {
            return translated;
        }
    }
    
    return `Error: ${code}`;
}
