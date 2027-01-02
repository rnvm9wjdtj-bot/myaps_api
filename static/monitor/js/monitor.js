/**
 * MyAPS 监控面板 JavaScript
 */

const API_BASE = '/monitor/api';
let resourceChart = null;
let dbLatencyChart = null;
let httpIoTrendChart = null;
let _inboundHourlyCache = null;
let _outboundHourlyCache = null;
// 收发请求 badge 小字：实时 RPM（近60秒滑动窗口），入站/出站分别缓存，合并渲染
let _httpIoInboundRpm = null;
let _httpIoOutboundRpm = null;

// 渲染 #http-io-badge-rpm 小字：仅当入站/出站任一 RPM 已有真实数据时显示
function updateHttpIoBadgeRpm() {
    const el = document.getElementById('http-io-badge-rpm');
    if (!el) return;
    if (_httpIoInboundRpm === null && _httpIoOutboundRpm === null) {
        el.style.display = 'none';
        return;
    }
    const inbound = _httpIoInboundRpm ?? 0;
    const outbound = _httpIoOutboundRpm ?? 0;
    el.textContent = (typeof i18n !== 'undefined')
        ? i18n.t('monitor.metric.http_io_rpm', { inbound, outbound })
        : `入 ${inbound} / 出 ${outbound} RPM`;
    el.style.display = 'inline';
}
let refreshInterval = null;
let originalTitle = document.title;
let titleAlertInterval = null;

// 监听语言切换，重建所有图表（确保翻译已加载）
window.addEventListener('langchange', () => {
    // 资源图表
    if (resourceChart) {
        resourceChart.destroy();
        resourceChart = null;
    }
    initResourceChart();
    // 账套延迟横向条形图
    if (dbLatencyChart) {
        dbLatencyChart.destroy();
        dbLatencyChart = null;
    }
    initDbLatencyChart();
    // HTTP I/O 小时趋势图（默认窗口大小由后端 HTTP_HOURLY_WINDOW_HOURS 决定）
    if (httpIoTrendChart) {
        httpIoTrendChart.destroy();
    }
    initHttpIoTrendChart();
    if (redisCombinedChart) {
        redisCombinedChart.destroy();
        redisCombinedChart = null;
    }
    initRedisCharts();
    // MySQL 服务端指标时序图随语言切换重建，并用缓存数据重绘
    if (dbServerTrendChart) {
        dbServerTrendChart.destroy();
        dbServerTrendChart = null;
    }
    initDbServerTrendChart();
    renderDbServerTrend();
    updateDbServerCards(_dbServerLatest);
    updateDbServerMiniBadge(_dbServerLatest);
    updateDbDetailMergedBadge();
    updateRedisBadge();
    renderDigestTable();
    renderBruteforceTable();
    refreshStatusIndicatorI18n();
    // 语言切换时重渲染收发请求 badge 小字（含插值文案）
    updateHttpIoBadgeRpm();
});

// 存储实际错误状态
let actualErrorState = {};
// 存储已确认的错误状态（用于比较状态变化）
let badgeConfirmedHasError = {};
// WebSocket 连接
let ws = null;
let wsReconnectInterval = null;
let wsReconnectAttempts = 0;
const MAX_RECONNECT_ATTEMPTS = 5;
const RECONNECT_DELAY = 3000;

// 超时机制
let lastActivityTime = Date.now();
let inactivityTimeout = null;
const INACTIVITY_TIMEOUT_MS = 180 * 60 * 1000; // 当连续不活动 180分钟时，触发超时
let isInactive = false;

// 数据缓存机制
const CACHE_DURATION = {
    environment: 60 * 60 * 1000, // 环境信息缓存1小时
    health: 30 * 1000, // 健康状态缓存30秒
    resource: 5 * 1000, // 资源信息缓存5秒
    time: 60 * 1000 // 时间格式化缓存1分钟
};

const CACHE_LIMIT = {
    data: 100, // 数据缓存最大条目数
    time: 500, // 时间格式化缓存最大条目数
    dom: 200 // DOM元素缓存最大条目数
};

const dataCache = {};

// DOM元素缓存
const domCache = {};

// 时间格式化缓存
const timeCache = {};

// 页面加载时设置默认日期
window.addEventListener('DOMContentLoaded', function() {
    const today = new Date().toISOString().split('T')[0];
    
    // 设置接收请求日期选择器的默认值
    const datePicker = document.getElementById('api-date-picker');
    if (datePicker) {
        datePicker.value = today;
    }
    
    // 设置发送请求日期选择器的默认值
    const outboundDatePicker = document.getElementById('outbound-date-picker');
    if (outboundDatePicker) {
        outboundDatePicker.value = today;
    }
});

// 获取DOM元素，优先从缓存中获取
function getElement(id) {
    if (!domCache[id]) {
        // 检查DOM缓存大小
        if (Object.keys(domCache).length >= CACHE_LIMIT.dom) {
            // 移除最早的缓存项
            const oldestKey = Object.keys(domCache)[0];
            delete domCache[oldestKey];
        }
        domCache[id] = document.getElementById(id);
    }
    return domCache[id];
}

// 轻量运维页跳转：先检查 ADMIN_PASSWORD 是否已配置
// om 页入口已收敛至 🖥️ emoji，且需「按住 Shift + 双击」才触发（降低普通用户误触概率）。
// 普通单击/悬停均无任何响应，鼠标指针保持普通样式不切换为手型。
async function openOmPage() {
    try {
        const resp = await fetch('/monitor/api/om/auth/status');
        const data = await resp.json();
        if (data.enabled) {
            window.open('/static/monitor/om.html', '_blank');
        } else {
            alert('⚠️ 运维功能未启用\n\n请在 .env 中配置 ADMIN_PASSWORD 后重启服务。');
        }
    } catch (e) {
        // 检查失败时默认放行，由 om.html 自身的登录遮罩拦截
        window.open('/static/monitor/om.html', '_blank');
    }
}

// 绑定隐藏入口：仅 #om-entry-emoji 在 Shift+Alt+双击 时触发
// （用 Shift+Alt 双键组合而非单 Shift：进一步提高误触门槛，普通用户即便双击也不会触发；
//   不用 Ctrl：macOS 下 Ctrl+单击会被映射为右键菜单，且跨平台行为不一致）
(function bindOmEntry() {
    const emoji = document.getElementById('om-entry-emoji');
    if (!emoji) return;
    emoji.addEventListener('dblclick', (e) => {
        if (e.shiftKey && e.altKey) {
            e.preventDefault();
            openOmPage();
        }
        // 其他双击（无修饰键 / 仅 Shift / 仅 Alt）：什么都不做（保持隐身）
    });
})();

// 平滑滚动数字（里程表式过渡）：仅当旧/新文本“数值+单位后缀”一致时插值，否则直接设置
function smoothSetText(el, newText, duration = 500) {
    if (!el) return;
    const parse = (t) => {
        const m = String(t).match(/^(-?\d+(?:\.\d+)?)(\s*.*)$/s);
        return m ? { num: parseFloat(m[1]), suffix: m[2], decimals: (m[1].split('.')[1] || '').length } : null;
    };
    const from = parse(el.textContent);
    const to = parse(newText);
    if (!from || !to || from.suffix !== to.suffix || from.num === to.num) {
        el.textContent = newText;
        return;
    }
    const start = performance.now();
    const step = (now) => {
        const p = Math.min((now - start) / duration, 1);
        const eased = 1 - Math.pow(1 - p, 3);
        const val = from.num + (to.num - from.num) * eased;
        el.textContent = `${val.toFixed(to.decimals)}${to.suffix}`;
        if (p < 1) requestAnimationFrame(step);
        else el.textContent = newText;
    };
    requestAnimationFrame(step);
}

// 从localStorage加载已确认的错误状态
function loadBadgeConfirmedHasError() {
    try {
        const stored = localStorage.getItem('badgeConfirmedHasError');
        if (stored) {
            badgeConfirmedHasError = JSON.parse(stored);
        }
    } catch (error) {
        console.error('加载已确认错误状态失败:', error);
        badgeConfirmedHasError = {};
    }
}

// 检查缓存是否有效
function isCacheValid(key) {
    const cacheItem = dataCache[key];
    if (!cacheItem) return false;
    const now = Date.now();
    return now - cacheItem.timestamp < CACHE_DURATION[key];
}

// 获取缓存数据
function getCachedData(key) {
    if (isCacheValid(key)) {
        return dataCache[key].data;
    }
    return null;
}

// 更新缓存数据
function updateCache(key, data) {
    // 检查数据缓存大小
    if (Object.keys(dataCache).length >= CACHE_LIMIT.data) {
        // 移除最早的缓存项
        let oldestKey = null;
        let oldestTimestamp = Infinity;
        Object.entries(dataCache).forEach(([k, v]) => {
            if (v.timestamp < oldestTimestamp) {
                oldestTimestamp = v.timestamp;
                oldestKey = k;
            }
        });
        if (oldestKey) {
            delete dataCache[oldestKey];
        }
    }
    dataCache[key] = {
        data: data,
        timestamp: Date.now()
    };
}

// 清理过期缓存
function cleanupCache() {
    const now = Date.now();
    
    // 清理数据缓存
    Object.entries(dataCache).forEach(([key, item]) => {
        if (now - item.timestamp >= CACHE_DURATION[key] || !CACHE_DURATION[key]) {
            delete dataCache[key];
        }
    });
    
    // 清理时间缓存
    if (Object.keys(timeCache).length >= CACHE_LIMIT.time) {
        // 保留最近使用的缓存项
        const sortedKeys = Object.keys(timeCache).sort((a, b) => {
            return timeCache[b].timestamp - timeCache[a].timestamp;
        });
        const keysToRemove = sortedKeys.slice(CACHE_LIMIT.time);
        keysToRemove.forEach(key => {
            delete timeCache[key];
        });
    }
}

// 定期清理缓存
setInterval(cleanupCache, 5 * 60 * 1000); // 每5分钟清理一次

// 节流函数
function throttle(func, wait) {
    let timeout;
    return function executedFunction(...args) {
        const later = () => {
            clearTimeout(timeout);
            func(...args);
        };
        clearTimeout(timeout);
        timeout = setTimeout(later, wait);
    };
}

// 防抖函数
function debounce(func, wait) {
    let timeout;
    return function executedFunction(...args) {
        const later = () => {
            clearTimeout(timeout);
            func(...args);
        };
        clearTimeout(timeout);
        timeout = setTimeout(later, wait);
    };
}

// 保存已确认的错误状态到localStorage
function saveBadgeConfirmedHasError() {
    try {
        localStorage.setItem('badgeConfirmedHasError', JSON.stringify(badgeConfirmedHasError));
    } catch (error) {
        console.error('保存已确认错误状态失败:', error);
    }
}

// 初始化主体
async function _initMonitorApp() {
    // 加载已确认的错误状态
    loadBadgeConfirmedHasError();
    initRedisCharts();
    initDbLatencyChart();
    initHttpIoTrendChart();
    fetchEnvironment();
    fetchSystemInfo();
    // 无论当前在哪个页面，都获取一次日志数据来检查未读状态
    await fetchLogsPage();
    await refreshAll();
    startAutoRefresh();
    initWebSocket();
    startInactivityTimer();
    // 每秒平滑刷新运行时长（不依赖轮询周期）
    setInterval(renderUptime, 1000);

    // 设置默认日期为今天
    const today = new Date().toISOString().split('T')[0];
    const datePicker = document.getElementById('api-date-picker');
    if (datePicker) {
        datePicker.value = today;
    }

    // 监听用户活动
    window.addEventListener('mousemove', resetInactivityTimer);
    window.addEventListener('keydown', resetInactivityTimer);
    window.addEventListener('scroll', resetInactivityTimer);
    window.addEventListener('click', resetInactivityTimer);
}

// 登录入口（遮罩按钮 / 回车触发）
async function doLogin() {
    await DbAdminAuth.doLogin(function () {
        // 登录成功：更新导航栏 badge
        renderDbAdminUserBadge();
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

// 登出：调后端销毁 session，清本地 token，隐藏 badge
async function dbAdminLogout() {
    if (!confirm('确定登出 db-admin 账号？')) return;
    try {
        await DbAdminAuth.fetch(`${API_BASE}/db-admin/auth/logout`, { method: 'POST' });
    } catch (e) {
        // 即使后端调用失败（如网络断），也要清本地 token
    }
    DbAdminAuth.clearToken();
    renderDbAdminUserBadge();   // 隐藏 badge
}

document.addEventListener('DOMContentLoaded', async () => {
    // 匿名访问：不弹遮罩，直接初始化（只读 GET 后端放行）
    renderDbAdminUserBadge();   // 页面刷新后恢复登录状态 badge
    await _initMonitorApp();
});

// 启动不活动计时器
function startInactivityTimer() {
    if (inactivityTimeout) {
        clearTimeout(inactivityTimeout);
    }
    inactivityTimeout = setTimeout(handleInactivityTimeout, INACTIVITY_TIMEOUT_MS);
}

// 重置不活动计时器
function resetInactivityTimer() {
    lastActivityTime = Date.now();
    if (isInactive) {
        // 如果之前处于不活动状态，更新状态但不自动重连
        isInactive = false;
        console.log('用户活动，更新监控状态但不自动重连');
    }
    startInactivityTimer();
}

// 处理不活动超时
function handleInactivityTimeout() {
    isInactive = true;
    console.log('用户长时间不活动，断开 WebSocket 连接并停止数据刷新');
    
    // 断开 WebSocket 连接
    closeWebSocket();
    
    // 断开实时日志流连接
    disconnectLiveLogStream();
    
    // 停止自动刷新
    if (refreshInterval) {
        clearTimeout(refreshInterval);
        refreshInterval = null;
    }
    
    // 显示提示信息
    applyStatusIndicator(
        'warning',
        'monitor.monitor.paused',
        '● 监控已暂停（长时间未活动）'
    );

    // 显示超时提示模态框
    showInactivityModal();
}

// 显示超时提示模态框
function showInactivityModal() {
    const modal = document.getElementById('inactivity-modal');
    if (modal) {
        modal.style.display = 'block';
    }
}

// 隐藏超时提示模态框
function hideInactivityModal() {
    const modal = document.getElementById('inactivity-modal');
    if (modal) {
        modal.style.display = 'none';
    }
}

// 恢复监控
function resumeMonitoring() {
    console.log('用户手动恢复监控');
    
    // 隐藏模态框
    hideInactivityModal();
    
    // 重置不活动状态
    isInactive = false;
    
    // 重新建立 WebSocket 连接
    initWebSocket();
    
    // 重新建立实时日志流连接
    connectLiveLogStream();
    
    // 重新启动自动刷新
    startAutoRefresh();
    
    // 立即刷新一次数据
    refreshAll();
    
    // 重置不活动计时器
    resetInactivityTimer();
}

// WebSocket 心跳相关变量
let wsHeartbeatInterval = null;
const WS_HEARTBEAT_INTERVAL = 30000; // 心跳间隔，30秒
const WS_RECONNECT_BASE_DELAY = 1000; // 基础重连延迟
const WS_MAX_RECONNECT_DELAY = 30000; // 最大重连延迟

// 初始化 WebSocket 连接
function initWebSocket() {
    // 如果用户不活动，不建立 WebSocket 连接
    if (isInactive) {
        console.log('用户不活动，跳过 WebSocket 连接初始化');
        return;
    }
    
    // 构建 WebSocket URL
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${protocol}//${window.location.host}/ws/monitor/ws`;
    
    // 关闭现有连接
    if (ws) {
        try {
            ws.close(1000, typeof i18n !== 'undefined' ? i18n.t('monitor.connection.reconnecting') : '重新连接');
        } catch (error) {
            console.error('关闭 WebSocket 连接失败:', error);
        }
        ws = null;
    }
    
    // 清除心跳定时器
    if (wsHeartbeatInterval) {
        clearInterval(wsHeartbeatInterval);
        wsHeartbeatInterval = null;
    }
    
    // 创建新连接
    try {
        ws = new WebSocket(wsUrl);
        
        // 连接建立
        ws.onopen = function() {
            console.log('WebSocket 连接已建立');
            wsReconnectAttempts = 0;
            if (wsReconnectInterval) {
                clearInterval(wsReconnectInterval);
                wsReconnectInterval = null;
            }
            
            // 启动心跳
            startWebSocketHeartbeat();
        };
        
        // 接收消息
        ws.onmessage = function(event) {
            try {
                const data = JSON.parse(event.data);
                if (data.type === 'monitor_data') {
                    handleWebSocketData(data.data);
                } else if (data.type === 'heartbeat_response') {
                    // 心跳响应处理
                }
            } catch (error) {
                console.error('解析 WebSocket 消息失败:', error);
            }
        };
        
        // 连接关闭
        ws.onclose = function(event) {
            console.log(`WebSocket 连接已关闭: ${event.code} - ${event.reason}`);
            // 清除心跳定时器
            if (wsHeartbeatInterval) {
                clearInterval(wsHeartbeatInterval);
                wsHeartbeatInterval = null;
            }
            // 只有在非手动关闭的情况下才尝试重连
            if (event.code !== 1000) {
                attemptReconnect();
            }
        };
        
        // 连接错误
        ws.onerror = function(error) {
            console.error('WebSocket 错误:', error);
        };
    } catch (error) {
        console.error('创建 WebSocket 连接失败:', error);
        attemptReconnect();
    }
}

// 启动 WebSocket 心跳
function startWebSocketHeartbeat() {
    // 清除现有心跳定时器
    if (wsHeartbeatInterval) {
        clearInterval(wsHeartbeatInterval);
        wsHeartbeatInterval = null;
    }
    
    // 设置新的心跳定时器
    wsHeartbeatInterval = setInterval(function() {
        if (ws && ws.readyState === WebSocket.OPEN) {
            try {
                ws.send(JSON.stringify({ type: 'heartbeat', timestamp: Date.now() }));
            } catch (error) {
                console.error('发送 WebSocket 心跳失败:', error);
                // 发送失败时尝试重连
                attemptReconnect();
            }
        } else if (ws && ws.readyState === WebSocket.CLOSED) {
            // 连接已关闭，尝试重连
            attemptReconnect();
        }
    }, WS_HEARTBEAT_INTERVAL);
}

// 尝试重新连接
function attemptReconnect() {
    if (isInactive) {
        console.log('用户不活动，跳过 WebSocket 重连');
        return;
    }
    
    if (wsReconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
        console.error('WebSocket 重连失败，已达到最大尝试次数');
        if (wsReconnectInterval) {
            clearInterval(wsReconnectInterval);
            wsReconnectInterval = null;
        }
        return;
    }
    
    wsReconnectAttempts++;
    console.log(`尝试重新连接 WebSocket (${wsReconnectAttempts}/${MAX_RECONNECT_ATTEMPTS})`);
    
    if (wsReconnectInterval) {
        clearInterval(wsReconnectInterval);
    }
    
    const delay = Math.min(
        RECONNECT_DELAY * Math.pow(2, wsReconnectAttempts - 1),
        30000
    );
    
    wsReconnectInterval = setTimeout(() => {
        initWebSocket();
    }, delay);
}

// 处理 WebSocket 数据
function handleWebSocketData(data) {
    // 如果用户不活动，不处理 WebSocket 数据
    if (isInactive) {
        console.log('用户不活动，跳过 WebSocket 数据处理');
        return;
    }
    
    // 检查系统状态是否为错误
    const statusIndicator = getElement('status-indicator');
    const isSystemError = statusIndicator && statusIndicator.classList.contains('error');
    
    // 如果系统状态正常，才处理数据并更新最后更新时间
    if (!isSystemError) {
        // 更新资源指标
        if (data.resource) {
            updateResourceDisplay(data.resource);
        }
        
        // 更新数据库指标
        if (data.database) {
            updateDatabaseDisplay(data.database);
        }
        
        // 更新调度器指标
        if (data.scheduler) {
            updateSchedulerDisplay(data.scheduler);
        }
        
        // 更新 HTTP 指标
        if (data.http) {
            updateHTTPDisplay(data.http);
        }
        
        // 更新对外 HTTP 指标
        if (data.outbound_http) {
            // 这里可以添加对外 HTTP 指标的更新逻辑
        }
        
        // 更新告警
        if (data.alerts) {
            updateAlertsDisplay(data.alerts);
        }
        
        // 更新日志数据
        if (data.logs) {
            updateLogsPageDisplay(data.logs);
        }
        
        // API/发送请求列表改由 refreshAll 走 DB 分页接口刷新（24h 口径），此处不再用 WS 数据覆盖

        // 更新事件辅助模块数据
        if (data.event_helpers) {
            updateEventHelpersDisplay(data.event_helpers);
        }
        
        // 更新事件处理概览
        if (data.events || data.binlog_listener) {
            // binlogAvailable：后端正常时 binlog_listener 至少带 running/pending_events 等字段；
            // 异常时 service.get_binlog_listener_status() 返回 error 包，WS 广播取 .get("binlog_listener", {}) 为空 dict
            const wsBinlogAvailable = !!(data.binlog_listener &&
                (data.binlog_listener.running !== undefined || data.binlog_listener.pending_events !== undefined));
            updateEventOverviewDisplay(data.events, data.binlog_listener || {}, wsBinlogAvailable);
        }
        
        // 更新 Redis 指标
        if (data.redis) {
            updateRedisDisplay(data.redis);
        }
        
        // 更新最后更新时间
        updateLastUpdateTime();
    }
    
    // 检查告警条件
    checkAlertConditions();
}

// 更新发送请求显示
function updateOutboundRequestsDisplay(data) {
    let requests = data.recent_requests || [];
    
    // 计算24小时前的时间戳
    const twentyFourHoursAgo = Date.now() / 1000 - (24 * 60 * 60);
    
    // 根据开关状态决定是否过滤本服务的请求，同时过滤最近24小时的请求
    const filteredRequests = showInternalRequests ? 
        requests.filter(request => request.timestamp >= twentyFourHoursAgo) : 
        requests.filter(request => {
            // 检查URL是否包含localhost或127.0.0.1，同时检查时间
            return !request.url.includes('localhost') && !request.url.includes('127.0.0.1') && request.timestamp >= twentyFourHoursAgo;
        });
    
    updateOutboundRequestsTable(filteredRequests);
    
    // 如果需要标记为已读，则将所有400+请求标记为已读
    if (shouldMarkOutboundRequestsAsRead) {
        const readStatus = getOutboundRequestReadStatus();
        filteredRequests.forEach(req => {
            if (req.status_code >= 400) {
                const requestId = generateOutboundRequestId(req.timestamp, req.method, req.url, req.status_code);
                readStatus.add(requestId);
            }
        });
        saveOutboundRequestReadStatus(readStatus);
        shouldMarkOutboundRequestsAsRead = false;
    }
    
    // 获取已读状态
    const readStatus = getOutboundRequestReadStatus();
    
    // 检查是否有未读的400+请求
    const hasUnreadErrors = filteredRequests.some(req => {
        if (req.status_code >= 400) {
            const requestId = generateOutboundRequestId(req.timestamp, req.method, req.url, req.status_code);
            return !readStatus.has(requestId);
        }
        return false;
    });
    
    // 更新发送请求页签的红点角标
    const outboundRequestsBadge = document.getElementById('outbound-requests-badge');
    if (outboundRequestsBadge) {
        outboundRequestsBadge.style.display = hasUnreadErrors ? 'inline-block' : 'none';
    }
}

// 关闭 WebSocket 连接
function closeWebSocket() {
    if (ws) {
        ws.close();
        ws = null;
    }
    if (wsReconnectInterval) {
        clearInterval(wsReconnectInterval);
        wsReconnectInterval = null;
    }
}

// 获取环境变量
async function fetchEnvironment() {
    // 检查缓存
    const cachedData = getCachedData('environment');
    if (cachedData) {
        updateTitleWithEnvironment(cachedData);
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/env`);
        const data = await response.json();
        updateCache('environment', data);
        updateTitleWithEnvironment(data);
    } catch (error) {
        console.error('获取环境变量失败:', error);
    }
}

// 宿主机硬件信息（一次性 fetch，写入 resource-badge-text 占位 span）
async function fetchSystemInfo() {
    try {
        const resp = await fetch(`${API_BASE}/system-info`);
        if (!resp.ok) return;
        const data = await resp.json();
        const el = document.getElementById('resource-badge-text');
        if (!el || !data.platform) return;
        // 优先使用后端返回的 os_detail（如 "Ubuntu 22.04 LTS (Server)"），
        // 缺失时回退到粗粒度 platform（"Linux" / "Windows"）
        const platform = data.os_detail || data.platform;
        const cpu = data.cpu_count ? `${data.cpu_count}C` : '';
        const ram = data.memory_total != null ? `${data.memory_total}GB RAM` : '';
        // 开机时刻：YYYY-MM-DD HH:mm:ss（本地时区，跨平台）
        let boot = '';
        if (data.boot_time) {
            try {
                const d = new Date(data.boot_time * 1000);
                const p = (n) => String(n).padStart(2, '0');
                boot = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
            } catch (_) {}
        }
        // 紧凑格式：Ubuntu 22.04 LTS (Server) · 8C · 15.62GB RAM · 2026-07-29 02:23:49
        // （emoji 🖥️ 已拆为独立的 #om-entry-emoji span，此处只写文字部分）
        el.textContent = `${[platform, cpu, ram, boot].filter(Boolean).join(' · ')}`;
    } catch (_) {
        // 硬件信息属于装饰性展示，失败静默降级
    }
}

// 更新title为环境变量
function updateTitleWithEnvironment(env) {
    const projectDir = env.project_dir || 'MyAPI';
    const projectJson = env.project_json.split('.')[0] || '';
    const panelText = typeof i18n !== 'undefined' ? i18n.t('monitor.panel') : '监控面板';
    originalTitle = `${projectDir} ${projectJson} ${panelText}`;
    document.title = originalTitle;
}

// 自动刷新
function startAutoRefresh() {
    if (refreshInterval) {
        clearTimeout(refreshInterval);
    }
    // 对齐到整 10 秒档位（墙钟 :00/:10/:20…）：先等到下一个 10 秒边界，之后每 10 秒轮询
    const msToNext10s = 10000 - (Date.now() % 10000);
    const tick = () => {
        refreshAll();
        refreshInterval = setTimeout(tick, 10000);
    };
    refreshInterval = setTimeout(tick, msToNext10s);
}

// 获取 Redis 指标
async function fetchRedis() {
    try {
        const response = await fetch(`${API_BASE}/overview`);
        const data = await response.json();
        if (data.redis) {
            updateRedisDisplay(data.redis);
        }
    } catch (error) {
        console.error('获取 Redis 指标失败:', error);
    }
}

// 刷新所有数据
async function refreshAll() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过数据刷新');
        return;
    }
    
    try {
        // 先检查健康状态
        await fetchHealth();
        
        // fetchHealth 已更新 healthChannelOffline；断连时跳过后续 fetch，
        // 以免各 fetch 的 catch 把徽章文案从 "后端离线" 覆盖回 "失败"/"加载异常" 等。
        if (!healthChannelOffline) {
            // 基础数据，无论哪个页面都需要刷新
            await Promise.all([
                fetchResource(),
                fetchDatabase(),
                fetchScheduler(),
                fetchHTTP(),
                fetchAlerts(),
                fetchOverviewOutboundRequests(),
                fetchEventOverview(),
                fetchRedis(),
                // 无论在哪个页面都刷新日志列表、API 请求记录和发送请求记录
                fetchLogsPage(),
                fetchAPIRequests(),
                fetchOutboundRequests()
            ]);
            
            // 只刷新当前页面的特定数据
            switch (currentPage) {
                case 'database':
                    await Promise.all([
                        fetchDatabaseDetail(),
                        fetchEventStats(),
                        fetchDeadlockStats()
                    ]);
                    break;
                case 'scheduler':
                    await fetchSchedulerPage();
                    break;
                case 'event-helpers':
                    await Promise.all([
                        fetchEventStats(),
                        fetchEventHelpers(),
                        fetchDeadLetterStats(),
                        fetchBinlogListenerStatus()
                    ]);
                    break;
            }
            
            updateLastUpdateTime();
        }
        
        checkAlertConditions();
    } catch (error) {
        console.error('刷新数据失败:', error);
    }
}

// 健康检查接口通道状态：/health 请求失败（监控后端不可达）时置 true，恢复成功后置 false。
// 不依赖已被注释屏蔽的 #status-indicator，作为“后端失连红灯”的独立事实源。
let healthChannelOffline = false;

// ============ 后端离线态统一管理 ============
// 上一轮是否处于离线态（用于检测状态翻转，避免重复 show/hide）
let _previousHealthOffline = false;
// 模态框是否被用户手动关闭过（仅在本次断连周期内有效；下次断连重新弹）
let _offlineModalDismissed = false;

// 需要统一置为 "后端离线" 文案的卡片徽章 ID（非 nav-badge，非 #alerts-badge / #resource-badge-text 这种子元素）
// 注意：resource-badge / db-server-badge / http-io-badge 有子元素结构
// （text 装配置文本 + rpm 小字），不能被一刀切 textContent，因此从列表中移除，
// 在离线态/恢复态函数里单独处理。
const _OFFLINE_BADGE_IDS = [
    'db-server-mini-badge',
    'scheduler-badge',
    'event-overview-badge',
    'db-detail-badge',
    'redis-badge',
    'scheduler-detail-badge',
    'callback-badge',
    'deduplicator-badge',
];
// 导航栏红点角标 + 铃铛角标：断连时隐藏（无数据可未读）
const _OFFLINE_NAV_BADGE_IDS = [
    'database-badge',
    'api-requests-badge',
    'outbound-requests-badge',
    'logs-badge',
    'alerts-badge',
];

const _t = (key, fallback) => (typeof i18n !== 'undefined' ? i18n.t(key) : fallback);

/**
 * 进入离线态：body 加类、所有卡片徽章置"后端离线"文案、数值置 stale、弹出模态框、
 * 后续轮询周期自动重连。幂等：healthChannelOffline 未翻转时不会重复执行。
 */
function _applyOfflineStateIfChanged() {
    if (_previousHealthOffline) {
        // 已离线 → 再次调用只保证模态框维持（用户关闭的话尊重；若未关闭则不动）
        if (!_offlineModalDismissed) showOfflineModal();
        return;
    }
    _previousHealthOffline = true;
    _offlineModalDismissed = false;

    // 1. body 标记离线
    document.body.classList.add('is-offline');

    // 2. 所有卡片徽章 → offline 文案 + 类
    const badgeText = _t('monitor.offline.badge_text', '后端离线');
    _OFFLINE_BADGE_IDS.forEach((id) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.classList.remove('healthy', 'warning', 'error', 'disabled');
        el.classList.add('offline');
        // 保留原 tooltip，但显式覆盖 textContent
        el.textContent = badgeText;
    });

    // 2a. resource-badge 单独处理：有子元素结构（#resource-badge-text + #header-uptime），
    // 不能一刀切 textContent；只保存内层宿主机配置，临时改为离线文案，保留 uptime 结构
    {
        const rb = document.getElementById('resource-badge');
        if (rb) {
            rb.classList.remove('healthy', 'warning', 'error', 'disabled');
            rb.classList.add('offline');
            const rbText = document.getElementById('resource-badge-text');
            if (rbText) {
                if (!rbText.dataset.offlineOrig) rbText.dataset.offlineOrig = rbText.textContent;
                rbText.textContent = badgeText;
            }
        }
    }

    // 2b. db-server-badge 单独处理：同 resource-badge 的子元素结构（#db-server-badge-text 装版本号
    // + #db-server-uptime 装 MySQL 实例运行时长），离线时只替换版本号文本，uptime 由 CSS 隐藏
    {
        const db = document.getElementById('db-server-badge');
        if (db) {
            db.classList.remove('healthy', 'warning', 'error', 'disabled');
            db.classList.add('offline');
            const dbText = document.getElementById('db-server-badge-text');
            if (dbText) {
                if (!dbText.dataset.offlineOrig) dbText.dataset.offlineOrig = dbText.textContent;
                dbText.textContent = badgeText;
            }
        }
    }

    // 2c. http-io-badge 单独处理：正常态只有 RPM 小字，离线时临时显示「后端离线」主文案
    // 并隐藏 RPM 小字；恢复后由下一轮 fetch 重新切回 healthy + 仅 RPM 小字。
    {
        const io = document.getElementById('http-io-badge');
        if (io) {
            io.classList.remove('healthy', 'warning', 'error', 'disabled');
            io.classList.add('offline');
            const ioText = document.getElementById('http-io-badge-text');
            if (ioText) {
                ioText.textContent = badgeText;
                ioText.style.display = 'inline';
            }
            const ioRpm = document.getElementById('http-io-badge-rpm');
            if (ioRpm) ioRpm.style.display = 'none';
        }
    }

    // 3. nav-badge / alerts-badge → 隐藏（没有未读内容）
    _OFFLINE_NAV_BADGE_IDS.forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.style.display = 'none';
    });

    // 4. 所有 .metric-value → stale 标记（数值保持显示，但整体灰色 + 删除线提示过时）
    document.querySelectorAll('.metric-value').forEach((el) => {
        if (!el.hasAttribute('data-offline-stale-bak')) {
            // 保存当前文本，便于恢复后 WS 推送自然覆盖；不在这里清空数据以免闪烁
            el.setAttribute('data-offline-stale-bak', el.textContent || '');
        }
        el.setAttribute('data-offline-stale', 'true');
    });

    // 5. 弹出断连模态
    showOfflineModal();
}

/**
 * 清除离线态：翻转 body class、徽章/数值恢复（靠下一轮 WS 推送 + refreshAll 自然填充）、
 * 关闭模态框。幂等。
 */
function _clearOfflineStateIfChanged() {
    if (!_previousHealthOffline) return;
    _previousHealthOffline = false;
    _offlineModalDismissed = false;

    document.body.classList.remove('is-offline');

    // 移除 stale 标记（WS 推送 + refreshAll 会用真实数据覆盖）
    document.querySelectorAll('.metric-value').forEach((el) => {
        el.removeAttribute('data-offline-stale');
        el.removeAttribute('data-offline-stale-bak');
    });

    // 徽章类恢复：移除 offline 类并清空文本，让下一轮 WS/fetch 用真实状态重写。
    _OFFLINE_BADGE_IDS.forEach((id) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.classList.remove('offline');
        el.textContent = '';  // 先置空，后续 updateXXX 会在拿到真实数据时填回正确文案
    });

    // resource-badge 单独还原：移除 offline 类、恢复 #resource-badge-text 原宿主机配置文本
    {
        const rb = document.getElementById('resource-badge');
        if (rb) {
            rb.classList.remove('offline');
            rb.classList.add('healthy');  // 正常态默认 healthy，updateResourceDisplay 会覆盖
            const rbText = document.getElementById('resource-badge-text');
            if (rbText && rbText.dataset.offlineOrig) {
                rbText.textContent = rbText.dataset.offlineOrig;
                delete rbText.dataset.offlineOrig;
            }
        }
    }

    // db-server-badge 单独还原：移除 offline 类、恢复 #db-server-badge-text 原版本号文本；
    // uptime 子元素无需手动还原——下一轮 fetchDbServerMetrics → updateDbServerBadge 会用真实数据重写。
    {
        const db = document.getElementById('db-server-badge');
        if (db) {
            db.classList.remove('offline');
            db.classList.add('healthy');
            const dbText = document.getElementById('db-server-badge-text');
            if (dbText && dbText.dataset.offlineOrig) {
                dbText.textContent = dbText.dataset.offlineOrig;
                delete dbText.dataset.offlineOrig;
            }
        }
    }

    // http-io-badge 单独还原：移除 offline 类、恢复 healthy；主文案隐藏（正常态只留 RPM 小字），
    // RPM 小字无需手动还原——下一轮 fetchHTTP/fetchOutboundHTTP → updateHttpIoBadgeRpm 会用真实数据重写。
    {
        const io = document.getElementById('http-io-badge');
        if (io) {
            io.classList.remove('offline');
            io.classList.add('healthy');
            const ioText = document.getElementById('http-io-badge-text');
            if (ioText) ioText.style.display = 'none';
        }
    }

    // nav-badge 恢复显示（下次 fetch 更新时会决定是否显示）
    _OFFLINE_NAV_BADGE_IDS.forEach((id) => {
        const el = document.getElementById(id);
        if (el && !el.dataset.offlineWasHidden) {
            // 留着 display:none——下轮 updateAlertsBadge/checkUnreadXXX 会根据真实未读计数重算；
            // 不必硬编码 inline style，避免覆盖掉 updateXXX 自身的 show() 时机
        }
    });

    hideOfflineModal();
    // 不在这里递归调用 refreshAll——调用方（通常就是 refreshAll 自己）会自然走后面的 fetchResource/fetchDatabase/...
    // 用真实数据覆盖徽章与数值；模态关闭后页面仍停留在当前刷新周期，下一条数据到来即可。
}

/** 显示后端断连模态框（非阻塞）。若已被用户 dismiss 过本次断连周期内不再自动弹。 */
function showOfflineModal() {
    if (_offlineModalDismissed) return;
    const modal = document.getElementById('offline-modal');
    if (!modal) return;
    modal.style.display = 'flex';
}

/** 关闭模态框。dismissed=true 时标记本次断连周期不再自动弹。 */
function hideOfflineModal() {
    const modal = document.getElementById('offline-modal');
    if (!modal) return;
    modal.style.display = 'none';
    _offlineModalDismissed = true;
}

/** 手动立即重试——立即打一轮 fetchHealth + refreshAll；模态框会因后续状态翻转自动关闭。 */
async function retryOfflineNow() {
    hideOfflineModal();
    if (typeof refreshAll === 'function') await refreshAll();
    if (typeof initWebSocket === 'function') initWebSocket();
}

// 暴露到 window 供模态框 onclick 属性使用
window.showOfflineModal = showOfflineModal;
window.hideOfflineModal = hideOfflineModal;
window.retryOfflineNow = retryOfflineNow;

// 检查告警条件并更新title
function checkAlertConditions() {
    const hasDbError = checkDatabaseError();
    const hasDatabaseOffline = checkDatabaseOffline();
    const hasUnreadLogs = checkUnreadLogs();
    const hasUnreadAlerts = checkUnreadAlerts();
    const hasUnreadErrorAlerts = checkUnreadErrorAlerts();
    const hasSystemError = checkSystemStatus();

    // 红灯（严重）口径：未读的 error 级铃铛告警、健康检查通道失联，
    // 或兼容旧链路的 #status-indicator.error / 数据库详情徽章 error；
    // 其余未读（warning 告警、未读日志、DB warning 徽章）为黄灯。
    const isCritical = hasUnreadErrorAlerts || healthChannelOffline
        || hasSystemError || hasDatabaseOffline;
    const hasAnyAlert = hasDbError || hasUnreadLogs || hasUnreadAlerts
        || hasSystemError || healthChannelOffline;

    if (hasAnyAlert) {
        // 仅 healthChannelOffline（后端断连）使用 ⛔️↔⚪️ 模式，其余场景保留原 🟡/🔴 规则
        startTitleAlert(isCritical, /*offlineMode=*/ healthChannelOffline);
    } else {
        stopTitleAlert();
    }
}

// 检查系统状态（兼容：仅当 #status-indicator 恢复显示且带 error 类时生效）
function checkSystemStatus() {
    const statusIndicator = document.getElementById('status-indicator');
    return !!statusIndicator && statusIndicator.classList.contains('error');
}

// 检查是否存在未读告警（与铃铛角标数字同源的内存未读计数；打开告警面板即清零）
function checkUnreadAlerts() {
    return typeof unreadAlertsCount !== 'undefined' && unreadAlertsCount > 0;
}

// 检查是否存在未读的 error 级系统告警（红灯口径；warning 级未读只亮黄灯）
function checkUnreadErrorAlerts() {
    return typeof unreadErrorAlertsCount !== 'undefined' && unreadErrorAlertsCount > 0;
}

// 概览「账套状态」探测健康（来自 /database 轮询）；原 #db-badge 已并入 #db-server-mini-badge
let _dbOverviewHealth = { ready: false, unhealthy: 0, total: 0 };

// 数据库页合并徽章 #db-detail-badge 的两份数据源：
// _dbDetailHealth 来自 /database 账套探测；_deadlockSummary 来自 /deadlock/stats
let _dbDetailHealth = { ready: false, unhealthy: 0, total: 0 };
let _deadlockSummary = null;

// 检查数据库错误
function checkDatabaseError() {
    // 概览页合并徽章的账套探测状态（徽章颜色虽融合了 MySQL 指标，全局告警只认真实账套异常）
    if (_dbOverviewHealth.ready && _dbOverviewHealth.unhealthy > 0) {
        return true;
    }
    
    // 数据库页合并徽章的 warning/error 可能来自死锁/熔断，全局告警只认真实账套异常，读缓存而非徽章 class
    if (_dbDetailHealth.ready && _dbDetailHealth.unhealthy > 0) {
        return true;
    }
    
    return false;
}

// 检查数据库离线
function checkDatabaseOffline() {
    // 概览合并徽章的 error 色可能来自 MySQL 服务端指标，数据库页合并徽章的 error 也可能来自死锁/熔断，
    // 均不能据此判定账套离线；离线（红灯）口径只认 _dbDetailHealth 中的账套异常（unhealthy > 0）
    
    return !!(_dbDetailHealth.ready && _dbDetailHealth.unhealthy > 0);
}

// 检查未读日志
function checkUnreadLogs() {
    // 检查日志页面的未读状态
    const unreadLogs = document.querySelectorAll('#logs-tbody tr.unread');
    const hasUnread = unreadLogs.length > 0;
    
    // 更新红点角标的显示
    const logsBadge = document.getElementById('logs-badge');
    if (logsBadge) {
        logsBadge.style.display = hasUnread ? 'inline-block' : 'none';
    }
    
    return hasUnread;
}

// 开始title闪烁；isCritical=true 时红灯/白灯交替（严重错误），否则黄灯/白灯交替（普通未读）；
// offlineMode=true（后端断连）时使用 ⛔️/⚪️ 专属模式，与其他场景隔离。
function startTitleAlert(isCritical, offlineMode = false) {
    if (titleAlertInterval) {
        clearInterval(titleAlertInterval);
    }

    let blinkState = 0;
    let blinkPattern;

    if (offlineMode) {
        // 后端断连专属模式：⛔️ 与白灯交替（仅断连场景使用，与严重错误的 🔴 区分）
        blinkPattern = [
            `⛔️ ${originalTitle}`,
            `⚪️ ${originalTitle}`,
            `⛔️ ${originalTitle}`,
            `⚪️ ${originalTitle}`
        ];
    } else if (isCritical) {
        // 其他严重错误（数据库离线、未读 error 级告警等）：红灯/白灯交替
        blinkPattern = [
            `🔴 ${originalTitle}`,
            `⚪️ ${originalTitle}`,
            `🔴 ${originalTitle}`,
            `⚪️ ${originalTitle}`
        ];
    } else {
        // 普通告警时的闪烁模式：黄灯与白灯交替，始终保留完整标题
        blinkPattern = [
            `🟡 ${originalTitle}`,
            `⚪️ ${originalTitle}`,
            `🟡 ${originalTitle}`,
            `⚪️ ${originalTitle}`
        ];
    }

    titleAlertInterval = setInterval(() => {
        // 循环切换闪烁状态
        blinkState = (blinkState + 1) % blinkPattern.length;
        document.title = blinkPattern[blinkState];

        // 每完成一轮闪烁（4次）后暂停一下，形成节律
        if (blinkState === 0) {
            clearInterval(titleAlertInterval);
            // 一轮结束后回到统一判定入口，避免在此复制一份条件导致口径漂移
            setTimeout(checkAlertConditions, 800); // 暂停时间，调整节律
        }
    }, 300); // 闪烁速度，调整闪烁频率
}

// 停止title闪烁
function stopTitleAlert() {
    if (titleAlertInterval) {
        clearInterval(titleAlertInterval);
        titleAlertInterval = null;
        document.title = originalTitle;
    }
}

// 获取健康状态
async function fetchHealth() {
    try {
        const response = await fetch(`${API_BASE}/health`);
        if (!response.ok) {
            throw new Error(`健康检查接口异常: HTTP ${response.status}`);
        }
        const data = await response.json();
        healthChannelOffline = false;
        updateHealthStatus(data);
        // 通道恢复 → 清除所有断连 UI（徽章/数值/模态）
        _clearOfflineStateIfChanged();
    } catch (error) {
        console.error('获取健康状态失败:', error);
        healthChannelOffline = true;
        // 通道断开 → 统一进入离线态（body class、徽章、模态、WS 重连保持原有链路）
        _applyOfflineStateIfChanged();
        setSystemStatus(
            'error',
            typeof i18n !== 'undefined' ? i18n.t('monitor.connection.failed') : '连接失败',
            'monitor.connection.failed'
        );
    } finally {
        // 通道状态可能刚翻转（失联/恢复），立即重算 title 灯色，不必等下一轮轮询
        checkAlertConditions();
    }
}

// 记录当前状态徽标的翻译键和兜底文案，供语言切换后重新应用。
let statusIndicatorI18n = {
    key: 'monitor.status.healthy',
    fallback: '● 系统正常'
};

// 统一更新状态徽标，确保 textContent、className 和 data-i18n 同步。
function applyStatusIndicator(statusClass, i18nKey, fallbackText) {
    const indicator = getElement('status-indicator');
    if (!indicator) return;

    statusIndicatorI18n = {
        key: i18nKey || null,
        fallback: fallbackText || ''
    };

    if (i18nKey) {
        indicator.setAttribute('data-i18n', i18nKey);
    } else {
        indicator.removeAttribute('data-i18n');
    }

    let text = fallbackText || '';
    if (i18nKey && typeof i18n !== 'undefined' && typeof i18n.t === 'function') {
        const translated = i18n.t(i18nKey);
        if (translated && translated !== i18nKey) {
            text = translated;
        }
    }

    if (text && !text.startsWith('●')) {
        text = `● ${text}`;
    }

    indicator.textContent = text;
    indicator.className = `status ${statusClass}`;
}

// 语言包切换后，按当前状态键重新生成徽标文案和圆点前缀。
function refreshStatusIndicatorI18n() {
    const indicator = document.getElementById('status-indicator');
    if (!indicator) return;

    const statusClass = Array.from(indicator.classList)
        .find((className) => className !== 'status') || 'healthy';

    applyStatusIndicator(
        statusClass,
        statusIndicatorI18n.key,
        statusIndicatorI18n.fallback
    );
}

// 更新健康状态显示
function updateHealthStatus(data) {
    const statusMap = {
        'healthy': {
            class: 'healthy',
            i18nKey: 'monitor.status.healthy',
            fallback: '● 系统正常'
        },
        'degraded': {
            class: 'warning',
            i18nKey: 'monitor.status.partial_warnings',
            fallback: '● 部分警告'
        },
        'unhealthy': {
            class: 'error',
            i18nKey: 'monitor.status.unhealthy',
            fallback: '● 系统异常'
        }
    };

    const status = statusMap[data.status] || statusMap['unhealthy'];
    applyStatusIndicator(status.class, status.i18nKey, status.fallback);
}

// 设置系统状态；传入 i18nKey 时同步 data-i18n，否则移除旧键避免翻译覆盖。
function setSystemStatus(status, text, i18nKey = null) {
    applyStatusIndicator(status, i18nKey, `● ${text}`);
}

// 获取资源指标
async function fetchResource() {
    try {
        const [resourceResponse, networkResponse] = await Promise.all([
            fetch(`${API_BASE}/resource`),
            fetch(`${API_BASE}/network/bandwidth`)
        ]);
        const resourceData = await resourceResponse.json();
        const networkData = await networkResponse.json();
        
        // 计算网络带宽（转换为 KB/s）
        let networkUpload = 0;
        let networkDownload = 0;
        if (networkData.total && !networkData.message) {
            networkUpload = Math.round(networkData.total.bps_sent / 1024 * 100) / 100;
            networkDownload = Math.round(networkData.total.bps_recv / 1024 * 100) / 100;
        }
        
        updateResourceDisplay(resourceData, networkUpload, networkDownload);
    } catch (error) {
        console.error('获取资源指标失败:', error);
    }
}

// 更新资源显示
function updateResourceDisplay(data, networkUpload = 0, networkDownload = 0) {
    if (data.error) {
        const resourceBadge = getElement('resource-badge');
        if (resourceBadge) resourceBadge.className = 'badge error';
        // 采集失败：重置运行时长基准，停止按旧数据跳秒
        uptimeBaseSeconds = 0;
        uptimeBaseTs = 0;
        const uptimeEl = getElement('uptime-usage');
        if (uptimeEl) uptimeEl.textContent = '--';
        return;
    }

    // CPU
    const cpuValue = data.cpu?.system || 0;
    smoothSetText(getElement('cpu-usage'), `${Math.round(cpuValue)}%`);
    const cpuBar = getElement('cpu-bar');
    cpuBar.style.width = `${Math.min(cpuValue, 100)}%`;
    cpuBar.className = `progress-fill ${getProgressClass(cpuValue)}`;

    // 内存（系统口径，与告警阈值一致；进程RSS/总内存放tooltip供参考）
    const memValue = data.memory?.used || 0;
    const memPercent = data.memory?.percent || 0;
    const memUsageEl = getElement('memory-usage');
    smoothSetText(memUsageEl, `${pad2(memValue)} M`);
    memUsageEl.title = `进程RSS: ${data.memory?.rss ?? '--'} M / 总内存: ${data.memory?.total ?? '--'} M`;
    getElement('memory-percent').textContent = `${pad2(memPercent)}%`;
    const memBar = getElement('memory-bar');
    memBar.style.width = `${Math.min(memPercent, 100)}%`;
    memBar.className = `progress-fill ${getProgressClass(memPercent)}`;

    // 磁盘空间
    const diskValue = data.disk?.used || 0;
    const diskPercent = data.disk?.percent || 0;
    const diskUsageEl = getElement('disk-usage');
    smoothSetText(diskUsageEl, `${pad2(diskValue)} G`);
    diskUsageEl.title = typeof i18n !== 'undefined'
        ? i18n.t('monitor.tip.disk', { free: data.disk?.free ?? '--', total: data.disk?.total ?? '--' })
        : `剩余: ${data.disk?.free ?? '--'} GB / 总量: ${data.disk?.total ?? '--'} GB`;
    getElement('disk-percent').textContent = `${pad2(diskPercent)}%`;
    const diskBar = getElement('disk-bar');
    diskBar.style.width = `${Math.min(diskPercent, 100)}%`;
    diskBar.className = `progress-fill ${getProgressClass(diskPercent)}`;

    // 系统负载 (load1/5/15，按核心数换算为百分比；原始值放 tooltip)
    const load = data.load || {};
    const cpuCount = data.cpu?.count || 1;
    const toLoadPercent = (v) => (typeof v === 'number' ? `${Math.round(v / cpuCount * 100)}%` : '--');
    const loadEl = getElement('load-value');
    loadEl.textContent = `${toLoadPercent(load.load1)} / ${toLoadPercent(load.load5)} / ${toLoadPercent(load.load15)}`;
    loadEl.title = typeof i18n !== 'undefined'
        ? i18n.t('monitor.tip.load', {
            load1: load.load1 ?? '--',
            load5: load.load5 ?? '--',
            load15: load.load15 ?? '--',
            count: cpuCount
        })
        : `原始负载: ${load.load1 ?? '--'} / ${load.load5 ?? '--'} / ${load.load15 ?? '--'}（${cpuCount} 核）`;

    // Swap
    const swapValue = data.swap?.used || 0;
    const swapPercent = data.swap?.percent || 0;
    const swapUsageEl = getElement('swap-usage');
    smoothSetText(swapUsageEl, `${pad2(swapValue)} M`);
    swapUsageEl.title = typeof i18n !== 'undefined'
        ? i18n.t('monitor.tip.swap', { total: data.swap?.total ?? '--' })
        : `Swap 总量: ${data.swap?.total ?? '--'} M`;
    getElement('swap-percent').textContent = `${pad2(swapPercent)}%`;
    const swapBar = getElement('swap-bar');
    swapBar.style.width = `${Math.min(swapPercent, 100)}%`;
    swapBar.className = `progress-fill ${getProgressClass(swapPercent)}`;

    // 事件循环阻塞（大数字=60秒窗口平均，与告警口径一致；进度条以1秒阈值为满格）
    const loopLag = data.loop_lag;
    if (loopLag) {
        const lagAvgMs = Math.round((loopLag.avg_60s || 0) * 1000);
        const lagMaxMs = Math.round((loopLag.max_60s || 0) * 1000);
        const lagLastMs = Math.round((loopLag.last || 0) * 1000);
        const lagAvgEl = getElement('loop-lag-avg');
        smoothSetText(lagAvgEl, `${lagAvgMs} ms`);
        lagAvgEl.title = typeof i18n !== 'undefined'
            ? i18n.t('monitor.tip.loop_lag', { last: lagLastMs, max: lagMaxMs })
            : `最近: ${lagLastMs} ms / 窗口最大: ${lagMaxMs} ms`;
        getElement('loop-lag-last').textContent = `最近 ${lagLastMs}ms`;
        const lagPercent = Math.min((loopLag.avg_60s || 0) * 100, 100);
        const lagBar = getElement('loop-lag-bar');
        lagBar.style.width = `${lagPercent}%`;
        lagBar.className = `progress-fill ${getProgressClass(lagPercent)}`;
    }

    // 进程文件描述符(Linux) / 句柄数(Windows)（跨平台）
    const fd = data.fd;
    const fdUsageEl = getElement('fd-usage');
    const fdPercentEl = getElement('fd-percent');
    const fdBar = getElement('fd-bar');
    const fdLabelEl = getElement('fd-label');
    if (fd && fdUsageEl) {
        const isHandles = fd.kind === 'handles';
        if (fdLabelEl) {
            fdLabelEl.textContent = isHandles
                ? (typeof i18n !== 'undefined' ? i18n.t('monitor.metric.handles') : '进程句柄数')
                : (typeof i18n !== 'undefined' ? i18n.t('monitor.metric.fd') : '进程文件描述符');
        }
        smoothSetText(fdUsageEl, `${fd.current ?? '--'}`);
        if (!isHandles && fd.percent != null) {
            fdPercentEl.textContent = `${pad2(fd.percent)}%`;
            fdPercentEl.style.display = '';
            fdBar.style.display = '';
            fdBar.style.width = `${Math.min(fd.percent, 100)}%`;
            fdBar.className = `progress-fill ${getProgressClass(fd.percent)}`;
        } else if (isHandles) {
            // Windows 句柄数无上限：复用 percent/进度条展示「每线程平均句柄数」
            // 句柄泄漏的典型信号是 handles 涨而 threads 不涨，比值会显著上升。
            // 阈值经验值：正常进程 5~50 句柄/线程；超过 100 提示关注，超过 200 视为告警。
            const threads = Number(data.threads) || 0;
            const handlesPerThread = threads > 0 ? (Number(fd.current) || 0) / threads : 0;
            const fmt = (v) => v >= 100 ? v.toFixed(0) : v.toFixed(1);
            fdPercentEl.textContent = `${fmt(handlesPerThread)}/线程`;
            fdPercentEl.style.display = '';
            fdBar.style.display = '';
            // 进度条按 200 句柄/线程为满格折算
            const barPercent = Math.min((handlesPerThread / 200) * 100, 100);
            fdBar.style.width = `${barPercent}%`;
            // 颜色按句柄/线程阈值分档：<100 绿、100~200 黄、>200 红
            const barClass = handlesPerThread > 200 ? 'progress-fill error'
                : handlesPerThread > 100 ? 'progress-fill warning'
                : 'progress-fill';
            fdBar.className = barClass;
        } else {
            // Linux 拿不到 percent 的降级场景：隐藏 percent 与进度条
            fdPercentEl.style.display = 'none';
            fdBar.style.display = 'none';
        }
        fdUsageEl.title = isHandles
            ? (typeof i18n !== 'undefined' ? i18n.t('monitor.tip.handles') : 'Windows 进程句柄总数；右侧为每线程平均句柄数，超过 100 提示关注句柄泄漏趋势')
            : (typeof i18n !== 'undefined'
                ? i18n.t('monitor.tip.fd', { soft: fd.soft ?? '--', hard: fd.hard ?? '--' })
                : `软限制: ${fd.soft ?? '--'} / 硬限制: ${fd.hard ?? '--'}`);
    } else if (fdUsageEl) {
        // 极端降级：完全拿不到 fd/句柄指标时保持占位，隐藏 percent/进度条
        smoothSetText(fdUsageEl, '--');
        if (fdPercentEl) fdPercentEl.style.display = 'none';
        if (fdBar) fdBar.style.display = 'none';
    }

    // 磁盘 I/O：主值=写(Input)·读(Output) IOPS，小字=平均 I/O 延迟 await，进度条=利用率（跨平台 psutil.disk_io_counters）
    const diskIO = data.disk_io;
    const diskIOIopsEl = getElement('disk-io-iops');
    const diskIOAwaitEl = getElement('disk-io-await');
    if (diskIOIopsEl && diskIOAwaitEl) {
        const readIops = diskIO?.read_iops ?? 0;
        const writeIops = diskIO?.write_iops ?? 0;
        const awaitMs = diskIO?.await_ms ?? 0;
        const utilPercent = diskIO?.util_percent ?? 0;
        const readBps = diskIO?.read_bps ?? 0;
        const writeBps = diskIO?.write_bps ?? 0;
        smoothSetText(diskIOIopsEl, `${pad2(writeIops)} · ${pad2(readIops)}`);
        smoothSetText(diskIOAwaitEl, `${pad2(awaitMs)} ms`);
        const ioTitle = `写入(Input): ${writeIops} IOPS · 读取(Output): ${readIops} IOPS · 平均延迟: ${awaitMs} ms · 读吞吐: ${formatBytes(readBps)}/s · 写吞吐: ${formatBytes(writeBps)}/s · 利用率: ${utilPercent}%`;
        diskIOIopsEl.title = ioTitle;
        diskIOAwaitEl.title = ioTitle;
        const diskIOBar = getElement('disk-io-bar');
        if (diskIOBar) {
            diskIOBar.style.width = `${Math.min(utilPercent, 100)}%`;
            diskIOBar.className = `progress-fill ${getProgressClass(utilPercent)}`;
        }
    }

    // 线程数（主值 + 峰值/变化副指标）
    const threadsCountEl = getElement('threads-count');
    if (threadsCountEl) smoothSetText(threadsCountEl, data.threads ?? '--');
    const threadsSubEl = getElement('threads-sub');
    if (threadsSubEl) {
        const peak = data.threads_peak;
        const delta = data.threads_delta;
        const deltaStr = (delta === undefined || delta === null) ? '--' : (delta > 0 ? `+${delta}` : `${delta}`);
        threadsSubEl.textContent = typeof i18n !== 'undefined'
            ? i18n.t('monitor.tip.threads_sub', { peak: peak ?? '--', delta: deltaStr })
            : `峰值 ${peak ?? '--'} · 变化 ${deltaStr}`;
        threadsSubEl.title = typeof i18n !== 'undefined'
            ? i18n.t('monitor.tip.threads')
            : '峰值：自启动以来最高线程数；变化：相对上次采样';
    }

    // 线程数进度条：无天然百分比，按后端告警阈值折算占用（阈值随配置回传，不再硬编码）
    const threads = data.threads || 0;
    const threadsThreshold = data.threads_threshold || 200;
    const threadsPercent = Math.min((threads / threadsThreshold) * 100, 100);
    const threadsBarEl = getElement('threads-bar');
    if (threadsBarEl) {
        threadsBarEl.style.width = `${threadsPercent}%`;
        threadsBarEl.className = `progress-fill ${getProgressClass(threadsPercent)}`;
    }

    // 运行时间：记录后端基准并立即渲染，配合每秒 ticker 平滑跳秒
    uptimeBaseSeconds = data.uptime || 0;
    uptimeBaseTs = Date.now();
    renderUptime();

    // 更新图表（包含网络带宽与磁盘利用率，叠加进程内存RSS占比）
    const procMemPercent = data.memory?.total > 0 ? (data.memory.rss / data.memory.total * 100) : 0;
    const diskUtilPercent = data.disk_io?.util_percent ?? 0;
    updateResourceChart(cpuValue, memPercent, networkUpload, networkDownload, procMemPercent, diskUtilPercent);

    // 更新徽章：正常态只写 className，不写 textContent——resource-badge 有子元素结构
    // （#resource-badge-text 装宿主机配置、#header-uptime 装运行时长），
    // 这些子元素的文案分别由 fetchSystemInfo 和 uptime 逻辑独立负责。
    const badge = getElement('resource-badge');
    if (badge && !badge.classList.contains('offline')) {
        badge.className = 'badge healthy';
    }
}

// 获取进度条颜色类
function getProgressClass(value) {
    if (value >= 80) return 'error';
    if (value >= 60) return 'warning';
    return '';
}

// 账套延迟条形图的颜色（Chart.js 可直接用的十六进制）
const DB_LATENCY_COLORS = {
    ok: '#52c41a',        // ≤100ms 绿
    warning: '#faad14',   // 100-500ms 黄
    error: '#f5222d',     // ≥500ms 红 / 不健康
    unknown: '#d1d5db',   // 无数据 灰
};

// 根据数据极值选一个"友好"的轴上限（1-2-5 步长系列）。
// 例如 2.3ms → 5, 8ms → 10, 15ms → 20, 60ms → 100, 520ms → 1000
function _niceCeil(x) {
    if (x <= 0) return 1;
    const pow10 = Math.pow(10, Math.floor(Math.log10(x)));
    const norm = x / pow10;            // 归一化到 [1, 10)
    let nice;
    if (norm <= 1) nice = 1;
    else if (norm <= 2) nice = 2;
    else if (norm <= 5) nice = 5;
    else nice = 10;                    // 8.x → 进位到 10
    return nice * pow10;
}

// 为双向轴分别生成正/负两侧刻度，并强制包含 0。
// 非对称 min/max 下若只设置一个 stepSize，Chart.js 可能从 min 开始排刻度而跳过 0。
function _buildDivergingAxisTicks(negativeMax, positiveMax, segmentsPerSide = 2, axisHeight = 120) {
    const ticks = [0];
    const totalRange = Math.max(1, Number(negativeMax) + Number(positiveMax));
    const minPixelGap = 18;
    const appendSide = (max, sign) => {
        const limit = Number(max);
        if (!Number.isFinite(limit) || limit <= 0) return;
        // 与原刻度密度保持一致：小于 10 的量程每侧只保留端点刻度，避免 1 被拆成 0.5。
        const sideSegments = limit >= 10 ? segmentsPerSide : 1;
        const step = _niceCeil(limit / sideSegments);
        const count = Math.max(1, Math.min(sideSegments, Math.round(limit / step)));
        let lastMagnitude = 0;
        for (let i = 1; i <= count; i += 1) {
            const value = sign * Math.min(limit, i * step);
            const magnitude = Math.abs(value);
            const pixelGap = ((magnitude - lastMagnitude) / totalRange) * axisHeight;
            // 非对称量程下，较小一侧可能只占几像素；跳过会与 0 重叠的刻度标签。
            if (pixelGap >= minPixelGap) {
                ticks.push(value);
                lastMagnitude = magnitude;
            }
        }
    };
    appendSide(negativeMax, -1);
    appendSide(positiveMax, 1);
    return ticks.sort((a, b) => a - b);
}


/**
 * 让 y（请求数）和 y2（流量）两个轴共享相同的零位比例，保证 0 刻度在 canvas 上对齐。
 *
 * 背景：两个轴单位不同（请求数 vs 字节），若各自按自身峰值独立决定 入站/出站 量程比例，
 * 零位会落在 canvas 不同高度，正反向比例也会因两轴互相拉伸而失真（一侧数据被压扁）。
 *
 * 核心思路：两轴必须使用**同一个**入站占比 targetRatio。为避免任一轴数据被截断，
 * 该比例需同时满足两轴的「入站峰值 ≤ 入站量程」「出站峰值 ≤ 出站量程」。
 * 我们先把两轴的峰值各自归一化到自身量程，再按归一化后的入站占比取平均，
 * 得到一个既不偏袒请求轴、也不偏袒流量轴的折中 targetRatio，使两侧量程同步对齐。
 * 当某侧峰值为 0 时，强制对称（min = -max），避免零位贴边。
 *
 * @param {object} yScale   - 请求数轴的 scale options 引用
 * @param {object} y2Scale  - 字节流量轴的 scale options 引用
 * @param {number} yNegPeak  - 请求数入站侧峰值（正整数）
 * @param {number} yPosPeak  - 请求数出站侧峰值（正整数）
 * @param {number} y2NegPeak - 字节流量入站侧峰值（正整数）
 * @param {number} y2PosPeak - 字节流量出站侧峰值（正整数）
 */
function _applyAlignedDivergingScales(yScale, y2Scale, yNegPeak, yPosPeak, y2NegPeak, y2PosPeak) {
    const niceSideMax = (peak) => {
        const value = Math.max(0, Number(peak) || 0);
        return value > 0 ? _niceCeil(value * 1.1) : 0;
    };

    // 先分别 nice 化（带 1.1 余量，给数据留一点呼吸空间）
    let yNeg = niceSideMax(yNegPeak);
    let yPos = niceSideMax(yPosPeak);
    let y2Neg = niceSideMax(y2NegPeak);
    let y2Pos = niceSideMax(y2PosPeak);

    // 全零兜底（两侧都没数据）
    if (yNeg === 0 && yPos === 0) { yNeg = 1; yPos = 1; }
    if (y2Neg === 0 && y2Pos === 0) { y2Neg = 1; y2Pos = 1; }
    // 单侧为零：强制对称（min = -max），保证零位在 canvas 中间
    if (yNeg === 0) yNeg = yPos;
    if (yPos === 0) yPos = yNeg;
    if (y2Neg === 0) y2Neg = y2Pos;
    if (y2Pos === 0) y2Pos = y2Neg;

    // 计算各自的入站占比（0 位从 canvas 底部算起的比例）
    const ratioY = yNeg / (yNeg + yPos);
    const ratioY2 = y2Neg / (y2Neg + y2Pos);

    // 取两轴入站占比的平均值作为共享 targetRatio：
    // 既不偏袒请求轴也不偏袒流量轴，两轴零位因此落在同一 canvas 高度，
    // 且正/反向比例不再因互相拉伸而失真。
    const targetRatio = (ratioY + ratioY2) / 2;

    // 对每个轴：按 targetRatio 分配正负侧，range 取两侧约束的较大值，保证数据不截断。
    // forceInteger=true 时对最终正负量程做 Math.ceil：请求数轴语义是「次数」，
    // targetRatio 平均后算出的 finalNeg/finalPos 可能是小数（如 2.69），
    // 会被 _buildDivergingAxisTicks 原样落成刻度（曾渲染出 ±2.7 的小数刻度）。
    // 字节轴（y2）允许非整数，保持原浮点逻辑。
    const adjustScale = (scale, neg, pos, forceInteger = false) => {
        const rangeFromNeg = neg / targetRatio;           // 入站侧约束：range 至少要这么大
        const rangeFromPos = pos / (1 - targetRatio);      // 出站侧约束
        const scaleRange = Math.max(rangeFromNeg, rangeFromPos);

        let finalNeg = scaleRange * targetRatio;
        let finalPos = scaleRange * (1 - targetRatio);
        if (forceInteger) {
            // 向上取整到整数，保证 limit 本身为整数，下游 step 生成的刻度也必然是整数
            finalNeg = Math.ceil(finalNeg);
            finalPos = Math.ceil(finalPos);
        }

        scale.min = -finalNeg;
        scale.max = finalPos;
        scale.afterBuildTicks = (s) => {
            const h = Math.max(1, Number(s.bottom) - Number(s.top) || 120);
            s.ticks = _buildDivergingAxisTicks(finalNeg, finalPos, 2, h)
                .map((v) => ({ value: v }));
        };
    };

    // y = 请求数轴（次数）→ 强制整数量程；y2 = 字节流量轴 → 允许非整数
    adjustScale(yScale, yNeg, yPos, true);
    adjustScale(y2Scale, y2Neg, y2Pos, false);
}

// 延迟阈值颜色（ms）：返回 Chart.js 颜色
function getDbLatencyColor(ms, isHealthy = true) {
    if (!isHealthy || ms == null || isNaN(ms)) return DB_LATENCY_COLORS.unknown;
    if (ms >= 500) return DB_LATENCY_COLORS.error;
    if (ms >= 100) return DB_LATENCY_COLORS.warning;
    return DB_LATENCY_COLORS.ok;
}

// 每个账套维护的历史采样窗口长度（用于计算 max / avg）
const DB_LATENCY_HISTORY_MAX = 20;
const DB_LATENCY_HISTORY = new Map(); // { dbName: [ms, ms, ...] }

// 把本轮采样推入历史窗口，滑动保留最近 N 个
function updateDbLatencyHistory(connections) {
    // 清理已消失的账套
    for (const name of DB_LATENCY_HISTORY.keys()) {
        if (!(name in connections)) DB_LATENCY_HISTORY.delete(name);
    }
    for (const [name, status] of Object.entries(connections || {})) {
        if (!status.healthy || status.response_time_ms == null) continue;
        let arr = DB_LATENCY_HISTORY.get(name);
        if (!arr) { arr = []; DB_LATENCY_HISTORY.set(name, arr); }
        arr.push(Math.round(status.response_time_ms));
        if (arr.length > DB_LATENCY_HISTORY_MAX) arr.shift();
    }
}

// 从历史数组中算 avg；不足 2 个样本时返回 null
function getDbLatencyAvg(name) {
    const arr = DB_LATENCY_HISTORY.get(name);
    if (!arr || arr.length < 2) return null;
    let sum = 0;
    for (const v of arr) sum += v;
    return Math.round(sum / arr.length);
}

// 初始化账套延迟双向条形图（蝴蝶图：左=历史平均延迟 / 右=瞬时延迟）
function initDbLatencyChart() {
    const canvas = document.getElementById('db-latency-chart');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    dbLatencyChart = new Chart(ctx, {
        type: 'bar',
        data: {
            labels: [],
            datasets: [
                {
                    // 左向：历史平均延迟 → floating bar [-avg, 0]，中性灰
                    label: typeof i18n !== 'undefined' ? i18n.t('monitor.card.db_status_latency_avg') : '平均延迟',
                    data: [],
                    backgroundColor: [],
                    borderWidth: 0,
                    borderRadius: 3,
                    maxBarThickness: 22,
                },
                {
                    // 右向：瞬时延迟（本轮采样） → floating bar [0, current]，按阈值染色
                    label: typeof i18n !== 'undefined' ? i18n.t('monitor.card.db_status_latency_instant') : '瞬时延迟',
                    data: [],
                    backgroundColor: [],
                    borderWidth: 0,
                    borderRadius: 3,
                    maxBarThickness: 22,
                },
            ],
        },
        options: {
            indexAxis: 'y',
            responsive: true,
            maintainAspectRatio: false,
            // 背靠背：禁用 grouped，两个 dataset 完全重叠在同一行，
            // floating bar [-avg, 0] 向左 / [0, inst] 向右，在中心 0 处背靠背。
            // 使用百分比柱宽 + maxBarThickness，避免初始化/尺寸变化时固定厚度超过类目间距。
            datasets: {
                bar: {
                    grouped: false,
                    categoryPercentage: 0.78,
                    barPercentage: 0.86,
                    maxBarThickness: 22,
                },
            },
            plugins: {
                legend: { display: false },
                title: {
                    display: true,
                    text: typeof i18n !== 'undefined' ? i18n.t('monitor.card.db_status_latency_title') : '连接响应延迟（ms）',
                    align: 'start',
                    padding: { bottom: 12 },
                    font: { size: 13, weight: 'normal' },
                },
                tooltip: {
                    callbacks: {
                        title: (items) => items[0].label,
                        label: (item) => {
                            const raw = item.raw;
                            if (raw == null) {
                                return item.dataset.label + ': ' + (typeof i18n !== 'undefined' ? i18n.t('monitor.metric.unhealthy') : '异常');
                            }
                            if (Array.isArray(raw)) {
                                const v = Math.abs(raw[0]) + Math.abs(raw[1]);
                                return `${item.dataset.label}: ${Math.round(v)} ms`;
                            }
                            return `${item.dataset.label}: ${Math.abs(raw)} ms`;
                        },
                    },
                },
            },
            scales: {
                x: {
                    beginAtZero: false,
                    min: -1,
                    max: 1,
                    ticks: {
                        callback: (v) => Math.abs(v),
                    },
                    grid: {
                        color: 'rgba(0,0,0,0.06)',
                    },
                },
                y: {
                    grid: { display: false },
                    ticks: {
                        font: { size: 12 },
                    },
                },
            },
            animation: {
                duration: 400,
                easing: 'easeOutQuart',
            },
            // 只让柱长相关属性参与动画；y/height 立即使用布局终态，
            // 避免首屏或 resize 的中间帧中相邻类目柱在纵向上重叠。
            animations: {
                numbers: {
                    properties: ['x', 'base', 'width'],
                },
            },
        },
        // bar 端点数值标注（Chart.js 原生不支持，用 afterDatasetsDraw 钩子自绘）
        plugins: [{
            id: 'dbLatencyDataLabels',
            afterDatasetsDraw(chart) {
                const ctx = chart.ctx;
                const meta0 = chart.getDatasetMeta(0); // 左向：历史平均
                const meta1 = chart.getDatasetMeta(1); // 右向：瞬时
                const fontSize = Math.max(10, Math.min(12, (meta0.data[0]?.height || 14) * 0.75));
                ctx.font = `${fontSize}px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
                ctx.textBaseline = 'middle';
                ctx.textAlign = 'right';
                ctx.fillStyle = '#555';
                drawDatasetLabels(ctx, meta0.data, true, chart.data.datasets[0].data);
                ctx.textAlign = 'left';
                ctx.fillStyle = '#222';
                drawDatasetLabels(ctx, meta1.data, false, chart.data.datasets[1].data);
            },
        }],
    });
}

// 在横向 floating bar 的"开口端"标注数值
// isLeft: true = bar 向左延伸（[-v, 0]），数值画在左端点；false = 向右延伸，画在右端点
function drawDatasetLabels(ctx, elements, isLeft, rawValues) {
    if (!elements) return;
    elements.forEach((bar, index) => {
        const raw = rawValues?.[index];
        if (!bar || raw == null) return;
        const v = Array.isArray(raw) ? Math.round(Math.abs(raw[0]) + Math.abs(raw[1])) : Math.round(Math.abs(raw));
        if (!v) return;
        const padding = 4;
        // 横向 bar 的 x/base 分别是长度方向的两个端点；height 才是柱体厚度。
        const left = Math.min(bar.x, bar.base);
        const right = Math.max(bar.x, bar.base);
        const x = isLeft ? left - padding : right + padding;
        const y = bar.y;
        ctx.fillText(String(v), x, y);
    });
}

// 更新账套延迟双向条形图（蝴蝶图）
function updateDbLatencyChart(connections, mainDb) {
    if (!dbLatencyChart) return;
    const entries = Object.entries(connections || {});
    if (entries.length === 0) {
        dbLatencyChart.data.labels = [];
        dbLatencyChart.data.datasets.forEach(ds => { ds.data = []; ds.backgroundColor = []; });
        dbLatencyChart.options.scales.x.min = -1;
        dbLatencyChart.options.scales.x.max = 1;
        // 空态：恢复默认最大柱厚和 canvas 高度
        for (const ds of dbLatencyChart.data.datasets) ds.maxBarThickness = 22;
        const canvas = document.getElementById('db-latency-chart');
        if (canvas) canvas.style.height = '100px';
        dbLatencyChart.resize();
        dbLatencyChart.update('none');
        return;
    }

    // 更新历史窗口
    updateDbLatencyHistory(connections);

    // 按主账套置顶、其余按瞬时延迟降序排列
    entries.sort((a, b) => {
        if (a[0] === mainDb) return -1;
        if (b[0] === mainDb) return 1;
        const va = (a[1].healthy && a[1].response_time_ms != null) ? a[1].response_time_ms : -1;
        const vb = (b[1].healthy && b[1].response_time_ms != null) ? b[1].response_time_ms : -1;
        return vb - va;
    });

    const labels = entries.map(([name]) => name === mainDb ? 'Ⓜ️ ' + name : name);
    // floating bar 格式：[start, end]
    const avgData = [];       // 左向：[-avg, 0]
    const avgColors = [];
    const instData = [];      // 右向：[0, current]
    const instColors = [];
    let peakAbs = 0;
    for (const [name, status] of entries) {
        const avg = getDbLatencyAvg(name);
        const inst = (status.healthy && status.response_time_ms != null)
            ? Math.round(status.response_time_ms)
            : null;
        // 左向：历史平均，灰色；无历史时长度 0
        if (avg != null) {
            avgData.push([-avg, 0]);
            avgColors.push('#8c8c8c');
            if (avg > peakAbs) peakAbs = avg;
        } else {
            avgData.push([0, 0]);
            avgColors.push(DB_LATENCY_COLORS.unknown);
        }
        // 右向：瞬时延迟，按阈值染色
        if (inst != null) {
            instData.push([0, inst]);
            instColors.push(getDbLatencyColor(inst, true));
            if (inst > peakAbs) peakAbs = inst;
        } else {
            instData.push([0, 0]);
            instColors.push(DB_LATENCY_COLORS.unknown);
        }
    }

    // x 轴对称范围：基于数据极值算友好上限，留 10% 呼吸空间 + 向上对齐到 1-2-5 步长
    // 无数据时 fallback 到 1，避免 0 导致轴不可用
    const xAbs = _niceCeil(Math.max(1, peakAbs * 1.1));
    dbLatencyChart.data.labels = labels;
    dbLatencyChart.data.datasets[0].data = avgData;
    dbLatencyChart.data.datasets[0].backgroundColor = avgColors;
    dbLatencyChart.data.datasets[1].data = instData;
    dbLatencyChart.data.datasets[1].backgroundColor = instColors;
    dbLatencyChart.options.scales.x.min = -xAbs;
    dbLatencyChart.options.scales.x.max = xAbs;

    // 动态 maxBarThickness：账套少时 bar 粗，多则 bar 细。
    // 只设置上限，实际厚度仍受类目间距约束，避免相邻柱体黏连。
    const n = entries.length;
    const thickness = Math.max(10, 22 - Math.max(0, n - 3) * 2);
    for (const ds of dbLatencyChart.data.datasets) {
        if (ds.maxBarThickness !== thickness) ds.maxBarThickness = thickness;
    }

    // 动态 canvas 高度：账套少时矮、多则高
    // 公式：60 + n * 32，clamp 到 [100, 300]
    const canvasHeight = Math.min(300, Math.max(100, 60 + n * 32));
    const canvas = document.getElementById('db-latency-chart');
    if (canvas) canvas.style.height = canvasHeight + 'px';

    // 让 Chart.js 重新读取容器尺寸
    dbLatencyChart.resize();
    dbLatencyChart.update('active');
}

// 存储上一次的告警列表
let previousAlerts = [];

let unreadAlertsCount = 0;
// 其中 level=error 的未读数，单独驱动 title 红灯；打开告警面板即与总未读一起清零
let unreadErrorAlertsCount = 0;
let alertsModalOpen = false;

// 打开告警弹窗
function openAlertsModal() {
    const modal = document.getElementById('alerts-modal');
    if (modal) {
        modal.style.display = 'flex';
        alertsModalOpen = true;
        unreadAlertsCount = 0;
        unreadErrorAlertsCount = 0;
        updateAlertsBadge();
        checkAlertConditions();
        fetchAlerts();
    }
}

// 关闭告警弹窗
function closeAlertsModal() {
    const modal = document.getElementById('alerts-modal');
    if (modal) {
        modal.style.display = 'none';
        alertsModalOpen = false;
    }
}

// 更新 header 告警 badge（红点/计数）
function updateAlertsBadge() {
    const badge = document.getElementById('alerts-badge');
    if (!badge) return;
    if (unreadAlertsCount > 0) {
        badge.textContent = unreadAlertsCount > 99 ? '99+' : String(unreadAlertsCount);
        badge.style.display = '';
    } else {
        badge.style.display = 'none';
    }
}

// 根据后端“当前告警项”数量控制铃铛按钮的显隐与摆动。
// 与角标解耦：角标数字跟未读数（打开面板即清零），按钮显隐/摆动跟告警是否仍存在；
// 因此打开面板后角标消失，只要告警未被清空，铃铛依旧显示并摆动。
function updateAlertsButtonState(alertCount) {
    const btn = document.getElementById('alerts-btn');
    if (!btn) return;
    const hasAlerts = Number(alertCount) > 0;
    btn.classList.toggle('has-alerts', hasAlerts);
    btn.style.display = hasAlerts ? 'inline-flex' : 'none';
}

// 格式化运行时间
// 运行时长平滑跳秒：后端上报的秒数与本地接收时刻
let uptimeBaseSeconds = 0;
let uptimeBaseTs = 0;

// MySQL 实例运行时长基准（与进程 uptime 同模式）：
// 后端每 10s 轮询返回 uptime_seconds 时校准基准，中间 9s 前端本地累加，平滑跳秒
let dbUptimeBaseSeconds = 0;
let dbUptimeBaseTs = 0;

function renderUptime() {
    const el = getElement('uptime-usage');
    if (el && uptimeBaseTs) {
        el.textContent = formatUptime(uptimeBaseSeconds + (Date.now() - uptimeBaseTs) / 1000, true);
    }
    // MySQL 实例运行时长同步跳秒（基准由 updateDbServerBadge 在拿到最新快照时校准）
    const dbEl = getElement('db-server-uptime-usage');
    if (dbEl && dbUptimeBaseTs) {
        dbEl.textContent = formatUptime(dbUptimeBaseSeconds + (Date.now() - dbUptimeBaseTs) / 1000, true);
    }
    // 数据库连接表格「最后检查」相对时间跳秒（复用同一每秒 ticker，避免多开 timer）
    document.querySelectorAll('.last-check-cell[data-last-check]').forEach(td => {
        const ts = parseFloat(td.dataset.lastCheck);
        if (Number.isFinite(ts)) td.textContent = _formatRelativeTime(ts);
    });
}

/**
 * 把 Unix 时间戳（秒）格式化成相对时间字符串（"X秒前" / "X分钟前" / "X小时前"）。
 * 阈值：< 60s 显示秒；< 3600s 显示分钟；≥ 3600s 显示小时；为 0 或未来时刻返回 "刚刚"。
 */
function _formatRelativeTime(tsSeconds) {
    const diff = Math.floor(Date.now() / 1000 - Number(tsSeconds));
    if (diff <= 0) return '刚刚';
    if (diff < 60) return `${diff}秒前`;
    if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
    return `${Math.floor(diff / 3600)}小时前`;
}

function formatUptime(seconds, skipCache = false) {
    const cacheKey = `uptime_${seconds}`;
    if (!skipCache) {
        // 检查缓存
        if (timeCache[cacheKey] && Date.now() - timeCache[cacheKey].timestamp < CACHE_DURATION.time) {
            return timeCache[cacheKey].value;
        }
    }

    const total = Math.max(0, Math.floor(seconds || 0));
    const days = Math.floor(total / 86400);
    const hours = Math.floor((total % 86400) / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const hh = String(hours).padStart(2, '0');
    const mm = String(minutes).padStart(2, '0');
    const ss = String(secs).padStart(2, '0');

    const result = `${days}d ${hh}:${mm}:${ss}`;

    // 更新缓存（跳秒场景 skipCache，避免每秒堆积无效缓存条目）
    if (!skipCache) {
        timeCache[cacheKey] = {
            value: result,
            timestamp: Date.now()
        };
    }

    return result;
}

// 资源图表悬停竖向标尺线插件（随 tooltip 激活项在对应 x 处绘制）
const resourceVerticalLinePlugin = {
    id: 'resourceVerticalLine',
    afterDraw(chart) {
        const tooltip = chart.tooltip;
        if (!tooltip || typeof tooltip.getActiveElements !== 'function') return;
        const active = tooltip.getActiveElements();
        if (!active.length) return;
        const x = active[0].element.x;
        const { top, bottom } = chart.chartArea;
        const ctx = chart.ctx;
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(x, top);
        ctx.lineTo(x, bottom);
        ctx.lineWidth = 1;
        ctx.strokeStyle = 'rgba(0, 0, 0, 0.25)';
        ctx.setLineDash([4, 4]);
        ctx.stroke();
        ctx.restore();
    }
};

// 初始化资源图表
function initResourceChart() {
    const ctx = document.getElementById('resource-chart').getContext('2d');
    resourceChart = new Chart(ctx, {
        type: 'line',
        data: {
            labels: [],
            datasets: [
                {
                    label: typeof i18n !== 'undefined' ? i18n.t('monitor.chart.cpu') : '系统CPU利用率',
                    data: [],
                    borderColor: '#d39102ff',
                    backgroundColor: 'rgba(184, 134, 11, 0.1)',
                    fill: true,
                    tension: 0.4,
                    yAxisID: 'y'
                },
                {
                    label: (typeof i18n !== 'undefined' && i18n.t('monitor.chart.disk_util')) || '磁盘I/O利用率',
                    data: [],
                    borderColor: '#ff69b4',
                    backgroundColor: 'rgba(255, 105, 180, 0.1)',
                    fill: false,
                    tension: 0.4,
                    yAxisID: 'y'
                },
                {
                    label: typeof i18n !== 'undefined' ? i18n.t('monitor.chart.memory') : '系统内存利用率',
                    data: [],
                    borderColor: '#9932cc',
                    backgroundColor: 'rgba(153, 50, 204, 0.1)',
                    fill: true,
                    tension: 0.4,
                    yAxisID: 'y'
                },
                {
                    label: (typeof i18n !== 'undefined' && i18n.t('monitor.chart.process_memory')) || '进程内存利用率',
                    data: [],
                    borderColor: '#9932cc',
                    borderDash: [6, 4],
                    fill: false,
                    tension: 0.4,
                    yAxisID: 'y'
                },
                {
                    label: typeof i18n !== 'undefined' ? i18n.t('monitor.chart.upload') : '网络上传速率',
                    data: [],
                    borderColor: '#98fb98',
                    backgroundColor: 'rgba(152, 251, 152, 0.1)',
                    fill: true,
                    tension: 0.4,
                    yAxisID: 'y1'
                },
                {
                    label: typeof i18n !== 'undefined' ? i18n.t('monitor.chart.download') : '网络下载速率',
                    data: [],
                    borderColor: '#87ceeb',
                    backgroundColor: 'rgba(135, 206, 235, 0.1)',
                    fill: true,
                    tension: 0.4,
                    yAxisID: 'y1'
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            elements: {
                // 隐藏折线节点，仅悬停时显示数据点
                point: { radius: 0, hoverRadius: 4, hitRadius: 8 }
            },
            scales: {
                x: {
                    ticks: {
                        autoSkip: false,
                        maxRotation: 0,
                        minRotation: 0,
                        callback: function(value) {
                            const label = this.getLabelForValue(value);
                            // 仅显示秒数为 00 的刻度，并省略秒位（显示 HH:MM）
                            return label.slice(-2) === '00' ? label.slice(0, 5) : '';
                        }
                    },
                    grid: {
                        display: false
                    }
                },
                y: {
                    type: 'linear',
                    display: true,
                    position: 'left',
                    beginAtZero: true,
                    max: 100,
                    title: {
                        display: true,
                        text: typeof i18n !== 'undefined' ? i18n.t('monitor.chart.cpu_memory_axis') : 'CPU / 内存 (%)'
                    }
                },
                y1: {
                    type: 'linear',
                    display: true,
                    position: 'right',
                    beginAtZero: true,
                    title: {
                        display: true,
                        text: typeof i18n !== 'undefined' ? i18n.t('monitor.chart.network_axis') : '网络上传 / 下载 (KB/s)'
                    },
                    grid: {
                        drawOnChartArea: false
                    }
                }
            },
            plugins: {
                legend: {
                    position: 'top'
                },
                tooltip: {
                    // 悬停列出该时刻全部指标，按坐标轴区分单位
                    mode: 'index',
                    intersect: false,
                    callbacks: {
                        label: function(context) {
                            const unit = context.dataset.yAxisID === 'y1' ? ' KB/s' : ' %';
                            const value = context.parsed.y;
                            return `${context.dataset.label}: ${value.toFixed(1)}${unit}`;
                        }
                    }
                }
            },
            animation: {
                duration: 300
            }
        },
        plugins: [resourceVerticalLinePlugin]
    });
}

// 资源图表采样：每 15 秒记一个点、最多 60 点 → 约 15 分钟时间跨度
const RESOURCE_CHART_SAMPLE_MS = 10000;   // 每 10 秒一个采样档
const RESOURCE_CHART_MAX_POINTS = 90;     // 90 点 × 10 秒 ≈ 15 分钟
let resourceChartLastSlot = -1;           // 上次落点所在的 10 秒档位

// 更新资源图表（按整 10 秒档位采样：每档只落一个点，label 取档起点，保证对齐整 10 秒）
function updateResourceChart(cpu, memory, networkUpload = 0, networkDownload = 0, processMemory = 0, diskUtil = 0) {
    const slot = Math.floor(Date.now() / RESOURCE_CHART_SAMPLE_MS);
    if (slot === resourceChartLastSlot) return;  // 本档已落点，跳过
    resourceChartLastSlot = slot;

    // 用档起点时间作为 label，保证刻度对齐整 10 秒（:00/:10/:20…）
    const now = new Date(slot * RESOURCE_CHART_SAMPLE_MS);
    const timeLabel = `${now.getHours().toString().padStart(2, '0')}:${now.getMinutes().toString().padStart(2, '0')}:${now.getSeconds().toString().padStart(2, '0')}`;

    resourceChart.data.labels.push(timeLabel);
    resourceChart.data.datasets[0].data.push(cpu);
    resourceChart.data.datasets[1].data.push(diskUtil);
    resourceChart.data.datasets[2].data.push(memory);
    resourceChart.data.datasets[3].data.push(processMemory);
    resourceChart.data.datasets[4].data.push(networkUpload);
    resourceChart.data.datasets[5].data.push(networkDownload);

    // 保持最多 RESOURCE_CHART_MAX_POINTS 个数据点（约 15 分钟）
    if (resourceChart.data.labels.length > RESOURCE_CHART_MAX_POINTS) {
        resourceChart.data.labels.shift();
        resourceChart.data.datasets.forEach(ds => ds.data.shift());
    }

    resourceChart.update('none');
}

// 获取数据库指标
async function fetchDatabase() {
    try {
        const response = await fetch(`${API_BASE}/database`);
        const data = await response.json();
        updateDatabaseDisplay(data);
    } catch (error) {
        console.error('获取数据库指标失败:', error);
    }
}

// 更新数据库显示
function updateDatabaseDisplay(data) {
    const connections = data.connections || {};
    const summary = connections.summary || {};
    const mainDb = data.main_db;
    const dbConnections = connections.connections || {};

    // 账套探测健康写入缓存，由 #db-server-mini-badge 融合渲染（原 #db-badge 已并入）
    _dbOverviewHealth = {
        ready: true,
        unhealthy: Number(summary.unhealthy || 0),
        total: Object.keys(dbConnections).length
    };
    updateDbServerMiniBadge(_dbServerLatest);
    
    // 更新数据库页签的红点角标
    const databaseBadge = getElement('database-badge');
    if (databaseBadge) {
        databaseBadge.style.display = summary.unhealthy > 0 ? 'inline-block' : 'none';
    }

    // 更新延迟横向条形图
    updateDbLatencyChart(dbConnections, mainDb);
    
    checkAlertConditions();
}

// 获取定时任务指标
async function fetchScheduler() {
    try {
        const response = await fetch(`${API_BASE}/scheduler`);
        const data = await response.json();
        updateSchedulerDisplay(data);
    } catch (error) {
        console.error('获取定时任务指标失败:', error);
    }
}


// 获取事件处理概览指标（事件聚合器 + binlog listener）——作为 WebSocket 之外的轮询兜底
async function fetchEventOverview() {
    try {
        const [eventsResp, binlogResp] = await Promise.all([
            fetch(`${API_BASE}/events`),
            fetch(`${API_BASE}/binlog-listener`),
        ]);
        if (!eventsResp.ok) {
            setEventOverviewBadge('failed');
            return;
        }
        const eventsData = await eventsResp.json();
        let binlogData = {};
        let binlogAvailable = false;
        if (binlogResp.ok) {
            const binlogWrapped = await binlogResp.json();
            // 后端 binlog_listener 出错时返回带 error 的包（无 binlog_listener key），
            // 此时 binlogWrapped.binlog_listener 为 undefined，|| {} 兜底后仍是空 dict
            binlogData = binlogWrapped.binlog_listener || {};
            binlogAvailable = !!(binlogWrapped.binlog_listener);
        }
        updateEventOverviewDisplay(eventsData, binlogData, binlogAvailable);
    } catch (error) {
        console.error('获取事件处理指标失败:', error);
        setEventOverviewBadge('failed');
    }
}

// 设置事件处理卡片徽章状态：healthy / unhealthy / failed
function setEventOverviewBadge(state) {
    const badge = getElement('event-overview-badge');
    if (!badge) return;
    if (state === 'failed') {
        badge.className = 'badge error';
        badge.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.metric.failed') : '错误';
    } else if (state === 'unhealthy') {
        badge.className = 'badge warning';
        badge.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.metric.unhealthy') : '异常';
    } else {
        badge.className = 'badge healthy';
        badge.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.metric.healthy') : '健康';
    }
}

function updateEventOverviewDisplay(eventsData, binlogData, binlogAvailable = true) {
    const summary = (eventsData && eventsData.summary) || {};
    const listener = binlogData || {};

    // 积压队列 —— binlog 监听器原始队列水位
    const pendingCount = listener.pending_events ?? '--';
    const pendingEl = getElement('event-pending');
    if (pendingEl) {
        pendingEl.textContent = pendingCount;
        // 根据背压阈值判定着色
        if (typeof pendingCount === 'number') {
            const threshold = listener.backpressure_threshold || 10000;
            const percent = threshold > 0 ? pendingCount / threshold : 0;
            if (percent >= 0.8) pendingEl.className = 'info-value error';
            else if (percent >= 0.3) pendingEl.className = 'info-value warning';
            else pendingEl.className = 'info-value';
        }
    }

    // 背压状态 —— normal / warning / critical → 红绿灯图标
    const bpState = listener.backpressure?.state || null;
    const bpEl = getElement('event-backpressure');
    if (bpEl) {
        const bpIconMap = { normal: '🟢', warning: '🟡', critical: '🔴' };
        bpEl.textContent = bpIconMap[bpState] || '⚪';
        const stateClassMap = { normal: 'info-value success', warning: 'info-value warning', critical: 'info-value error' };
        bpEl.className = stateClassMap[bpState] || 'info-value';
    }

    // 已处理 —— 今日处理数（本地自然日零点自动归零，后端 EventAggregator.processed_today 计数器）
    const procEl = getElement('event-processed');
    if (procEl) procEl.textContent = summary.processed_today ?? '--';

    // 卡片 header badge 判定
    if (eventsData && eventsData.error) {
        setEventOverviewBadge('failed');
    } else if (!binlogAvailable || bpState === 'critical' || (summary.total_failed || 0) > 0) {
        // binlog 数据不可用（HTTP 失败或后端返回空包）、背压严重、或事件处理有失败 → unhealthy
        setEventOverviewBadge('unhealthy');
    } else {
        setEventOverviewBadge('healthy');
    }
}

// 更新定时任务显示
function updateSchedulerDisplay(data) {
    const scheduler = data.scheduler || {};
    const jobs = data.jobs || [];
    const stats = data.scheduler_stats || {};

    // 调度器运行状态 badge（卡片 header 仍保留运行/停止状态，便于快速感知）
    const badge = getElement('scheduler-badge');
    if (scheduler.running) {
        badge.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.status.running') : '运行中';
        badge.className = 'badge healthy';
    } else {
        badge.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.status.stopped') : '已停止';
        badge.className = 'badge warning';
    }

    // 更新任务数量
    getElement('job-count').textContent = jobs.length;

    // 更新执行统计：scheduler_stats 从 scheduler_manager 直接输出，含窗口平均
    const totalEl = getElement('scheduler-execution-total');
    const avgEl = getElement('scheduler-avg-duration');
    if (totalEl) totalEl.textContent = stats.execution_total ?? '--';
    if (avgEl) {
        const avg = stats.avg_duration_window ?? stats.avg_duration;
        avgEl.textContent = avg != null ? `${Math.round(avg * 1000)} ms` : '--';
    }

    // 任务执行统计（错过执行/超时中止/执行异常，进程内累计）
    const taskStats = data.task_stats || {};
    const misfireEl = getElement('misfire-count');
    if (misfireEl) misfireEl.textContent = taskStats.misfire_count ?? 0;
    const timeoutEl = getElement('timeout-count');
    if (timeoutEl) timeoutEl.textContent = taskStats.timeout_count ?? 0;
    const errorEl = getElement('error-count');
    if (errorEl) {
        const errVal = taskStats.error_count ?? 0;
        errorEl.textContent = errVal;
        errorEl.className = errVal > 0 ? 'info-value error' : 'info-value';
    }

    // 更新任务列表（如果元素存在）
    const listEl = getElement('job-list');
    if (listEl) {
        if (jobs.length === 0) {
            listEl.innerHTML = '<div class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_scheduler') : '暂无定时任务') + '</div>';
            return;
        }

        // 使用文档片段进行批量DOM操作
        const fragment = document.createDocumentFragment();
        jobs.forEach(job => {
            const jobItem = document.createElement('div');
            jobItem.className = 'job-item';
            jobItem.innerHTML = `
                <div class="job-info">
                    <span class="job-name">${job.name || job.id}</span>
                    <span class="job-trigger">${job.trigger}</span>
                </div>
                <span class="job-next">${job.next_run_time ? formatDateTime(job.next_run_time) : (typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.not_scheduled') : '未计划')}</span>
            `;
            fragment.appendChild(jobItem);
        });
        
        // 清空并添加新内容
        listEl.innerHTML = '';
        listEl.appendChild(fragment);
    }
}

// 格式化日期时间
function formatDateTime(dateValue) {
    if (!dateValue) return typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.never_run') : '从未执行';
    
    // 检查缓存
    const cacheKey = `datetime_${dateValue}`;
    if (timeCache[cacheKey] && Date.now() - timeCache[cacheKey].timestamp < CACHE_DURATION.time) {
        return timeCache[cacheKey].value;
    }
    
    let date;
    if (typeof dateValue === 'number') {
        // 处理时间戳（秒）
        date = new Date(dateValue * 1000);
    } else if (typeof dateValue === 'string') {
        // 处理ISO字符串
        date = new Date(dateValue);
    } else {
        // 处理其他格式
        date = new Date(dateValue);
    }
    
    if (isNaN(date.getTime())) {
        return typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.never_run') : '从未执行';
    }
    
    const result = `${date.getFullYear()}-${(date.getMonth() + 1).toString().padStart(2, '0')}-${date.getDate().toString().padStart(2, '0')} ${date.getHours().toString().padStart(2, '0')}:${date.getMinutes().toString().padStart(2, '0')}`;
    
    // 更新缓存
    timeCache[cacheKey] = {
        value: result,
        timestamp: Date.now()
    };
    
    return result;
}

// 获取告警
async function fetchAlerts() {
    try {
        const response = await fetch(`${API_BASE}/alerts?limit=10`);
        const data = await response.json();
        updateAlertsDisplay(data.alerts || []);
    } catch (error) {
        console.error('获取告警失败:', error);
    }
}

// 获取 HTTP 指标
async function fetchHTTP() {
    try {
        const response = await fetch(`${API_BASE}/http`);
        const data = await response.json();
        updateHTTPDisplay(data);
    } catch (error) {
        console.error('获取 HTTP 指标失败:', error);
    }
}

// 更新 HTTP 显示
function updateHTTPDisplay(data) {
    const recentRequests = data.recent_requests || [];
    
    // 计算24小时前的时间戳
    const twentyFourHoursAgo = Date.now() / 1000 - (24 * 60 * 60);
    
    // 过滤最近24小时的请求
    const filteredRequests = recentRequests.filter(request => request.timestamp >= twentyFourHoursAgo);
    
    // 重新计算24小时内的汇总数据
    const totalRequests = filteredRequests.length;
    const errorRequests = filteredRequests.filter(req => req.status_code >= 400).length;
    const totalResponseTime = filteredRequests.reduce((sum, req) => sum + req.duration, 0);
    const errorRate = totalRequests > 0 ? (errorRequests / totalRequests) * 100 : 0;
    const avgResponseTime = totalRequests > 0 ? totalResponseTime / totalRequests : 0;
    
    // 优先使用后端“最近 24 小时”聚合；缺失则回退到本地 recent_requests 重算
    const s24 = data.summary_24h;
    const summary = s24 ? {
        total_requests: s24.total_requests,
        error_rate: s24.error_rate,
        avg_response_time: s24.avg_response_time,
        requests_per_minute: s24.requests_per_minute,
        qps: s24.qps
    } : {
        total_requests: totalRequests,
        error_rate: errorRate,
        avg_response_time: avgResponseTime,
        requests_per_minute: 0,
        qps: 0
    };

    // 24h hourly trend：从后端 summary_24h 拿（storage.get_summary 已扩展 hourly 字段）
    _inboundHourlyCache = (s24 && s24.hourly) || null;
    updateHttpIoTrendChart(_inboundHourlyCache, _outboundHourlyCache);

    // 更新汇总数据（收发请求已合并为一张表，入站行使用以下 id；出站行由 updateOverviewOutboundSummary 写入）
    getElement('http-total').textContent = summary.total_requests || 0;
    getElement('http-avg-time').textContent = ((summary.avg_response_time || 0) * 1000).toFixed(0) + 'ms';
    // HTTP 入站流量：优先使用 summary_24h.hourly 求和，与总请求数/趋势图同为 24h DB 聚合；
    // 仅在后端未返回 hourly 时回退到 collector 进程累计值（重启会清零）。
    const inboundHourly = s24 && Array.isArray(s24.hourly) ? s24.hourly : null;
    const inboundRequestBytes = inboundHourly
        ? _sumHourlyBytes(inboundHourly, 'inbound_bytes')
        : (data.summary?.total_inbound_bytes ?? 0);
    const inboundResponseBytes = inboundHourly
        ? _sumHourlyBytes(inboundHourly, 'outbound_bytes')
        : (data.summary?.total_outbound_bytes ?? 0);
    getElement('http-total-inbound').textContent = formatBytes(inboundRequestBytes);
    getElement('http-total-outbound').textContent = formatBytes(inboundResponseBytes);

    // 收发请求统一徽章：正常态只保留绿色 + RPM 小字，不再显示「运行中」主文案
    // （绿色 healthy 已足够指示运行正常；错误率高低在表格错误率列直接体现）
    const badge = getElement('http-io-badge');
    if (badge) {
        badge.className = 'badge healthy';
        // 正常态主文案隐藏（仅离线态由 offline 分支临时显示「后端离线」）
        const badgeText = getElement('http-io-badge-text');
        if (badgeText) badgeText.style.display = 'none';
    }
    // 缓存入站实时 RPM，供 badge 小字合并渲染（出站在 fetchOutboundHTTP 中另存）
    _httpIoInboundRpm = (data.summary && typeof data.summary.requests_per_minute === 'number')
        ? data.summary.requests_per_minute : 0;
    updateHttpIoBadgeRpm();
    
    // 更新接收请求页签的红点角标（仅在异常状态发生变化时显示）
    const apiRequestsBadge = getElement('api-requests-badge');
    if (apiRequestsBadge) {
        const hasErrors = summary.error_rate > 0;
        actualErrorState['api-requests'] = hasErrors;
        const confirmedHasError = badgeConfirmedHasError['api-requests'];
        const errorStateChanged = hasErrors !== confirmedHasError;
        apiRequestsBadge.style.display = errorStateChanged ? 'inline-block' : 'none';
        // 更新已确认的错误状态，确保下次比较正确
        badgeConfirmedHasError['api-requests'] = hasErrors;
        // 保存已确认的错误状态到localStorage
        saveBadgeConfirmedHasError();
    }

    // 更新状态码分布（如果元素存在）
    const statusCodesEl = getElement('http-status-codes');
    if (statusCodesEl) {
        const statusCodes = data.status_codes || {};

        if (Object.keys(statusCodes).length === 0) {
            statusCodesEl.innerHTML = '<div class="no-data">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_http_requests') : '暂无接收请求') + '</div>';
        } else {
            statusCodesEl.innerHTML = Object.entries(statusCodes).map(([code, count]) => {
                const codeClass = code.startsWith('2') ? 'success' : (code.startsWith('3') ? 'redirect' : 'error');
                return `
                    <div class="status-code-item">
                        <span class="status-code ${codeClass}">${code}</span>
                        <span>${count}</span>
                    </div>
                `;
            }).join('');
        }
    }

    // 更新路径统计（如果元素存在）
    const pathsEl = getElement('http-paths');
    if (pathsEl) {
        const pathStats = data.path_stats || {};

        if (Object.keys(pathStats).length === 0) {
            pathsEl.innerHTML = '<div class="no-data">&nbsp;</div>';
        } else {
            const sortedPaths = Object.entries(pathStats)
                .sort((a, b) => b[1].count - a[1].count)
                .slice(0, 10);

            pathsEl.innerHTML = sortedPaths.map(([path, stats]) => `
                <div class="http-path-item">
                    <div class="http-path-info">
                        <span class="http-path-name">${path}</span>
                        <div class="http-path-stats">
                            <span>${typeof i18n !== 'undefined' ? i18n.t('monitor.metric.avg_time') : '平均'}: ${(stats.avg_time * 1000).toFixed(0)}ms</span>
                            ${stats.errors > 0 ? `<span style="color: var(--error-color)">${typeof i18n !== 'undefined' ? i18n.t('monitor.metric.failed') : '错误'}: ${stats.errors}</span>` : ''}
                            ${stats.slow_requests > 0 ? `<span style="color: var(--warning-color)">${typeof i18n !== 'undefined' ? i18n.t('monitor.metric.requests_slow') : '慢请求'}: ${stats.slow_requests}</span>` : ''}
                        </div>
                    </div>
                    <span class="http-path-count">${stats.count}</span>
                </div>
            `).join('');
        }
    }
}

// 更新告警显示
function updateAlertsDisplay(alerts) {
    const listEl = getElement('alert-list');

    // 按钮显隐/摆动只取决于当前告警项数量；须放在空列表 early-return 之前，空列表才能隐藏按钮
    updateAlertsButtonState(Array.isArray(alerts) ? alerts.length : 0);

    if (alerts.length === 0) {
        listEl.innerHTML = '<div class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_alerts') : '暂无告警') + '</div>';
        previousAlerts = [];
        return;
    }

    // 翻译后端告警消息
    const translateAlertMessage = (message) => {
        if (typeof i18n === 'undefined') return message;
        
        // 告警消息映射表（key 必须与 i18n 表里的完整 key 对齐，含 monitor. 前缀）
        const alertMessageMap = {
            '调度器未运行': 'monitor.alert.scheduler_not_running',
            '数据库连接失败': 'monitor.alert.db_connection_failed',
            'Redis连接失败': 'monitor.alert.redis_connection_failed',
            '事件监听器已停止': 'monitor.alert.event_listener_stopped',
            'Binlog监听器已停止': 'monitor.alert.binlog_listener_stopped',
            '错误率过高': 'monitor.alert.high_error_rate',
            '内存使用警告': 'monitor.alert.memory_warning',
            'CPU使用警告': 'monitor.alert.cpu_warning'
        };
        
        const key = alertMessageMap[message];
        return key ? (i18n.t(key) || message) : message;
    };

    // 提取告警稳定类别（去冒号后内容、括号内容与数字），与后端归一化口径一致
    const normalizeAlertKey = (message) => {
        return (message || '')
            .split(':')[0]
            .replace(/\([^)]*\)/g, '')
            .replace(/\d+(?:\.\d+)?/g, '')
            .trim();
    };
    // 生成告警类型标识
    const getAlertType = (alert) => {
        return `${alert.source}_${normalizeAlertKey(alert.message)}`;
    };

    // 生成告警HTML
    const alertElements = alerts.map(alert => {
        const alertType = getAlertType(alert);
        // 检查是否是更新的告警
        const isUpdated = previousAlerts.some(prevAlert => {
            return getAlertType(prevAlert) === alertType && prevAlert.timestamp !== alert.timestamp;
        });
        const updatedClass = isUpdated ? 'alert-updated' : '';
        const translatedMessage = translateAlertMessage(alert.message);
        
        return `
            <div class="alert-item ${alert.level} ${updatedClass}">
                <span class="alert-message">${translatedMessage}</span>
                <span class="alert-time">${formatDateTime(alert.timestamp, 'date')}</span>
            </div>
        `;
    }).join('');

    listEl.innerHTML = alertElements;

    // 为更新的告警添加闪烁效果
    const updatedAlerts = listEl.querySelectorAll('.alert-updated');
    updatedAlerts.forEach(alertEl => {
        // 添加闪烁动画类
        alertEl.classList.add('alert-flashing');
        // 10秒后移除闪烁效果
        setTimeout(() => {
            alertEl.classList.remove('alert-flashing');
        }, 10000);
    });

    // 更新上一次的告警列表，并在弹窗关闭时累加未读数
    if (!alertsModalOpen) {
        let newCount = 0;
        let newErrorCount = 0;
        for (const a of alerts) {
            // 去重键与列表更新高亮统一使用 getAlertType：忽略 timestamp、括号内容和波动数值。
            // 不能只比较冒号前缀，Swap/CPU 等无冒号文案中的 53.0% -> 52.9% 会被误判为新告警。
            const currentAlertType = getAlertType(a);
            const existed = previousAlerts.some(p => getAlertType(p) === currentAlertType);
            if (!existed) {
                newCount += 1;
                // 仅 error 级新告警计入红灯未读；warning 及以下保持黄灯
                if (a.level === 'error') newErrorCount += 1;
            }
        }
        if (newCount > 0) unreadAlertsCount += newCount;
        if (newErrorCount > 0) unreadErrorAlertsCount += newErrorCount;
    } else {
        unreadAlertsCount = 0;
        unreadErrorAlertsCount = 0;
    }
    updateAlertsBadge();
    // 未读计数可能刚累加（新告警）或在面板打开时被清零，立即同步 title 闪烁，不必等下一轮定时刷新
    checkAlertConditions();

    previousAlerts = [...alerts];

}

// 统一的日期时间格式化函数
function formatDateTime(timestamp, format = 'relative') {
    // 检查缓存
    const cacheKey = `datetime_${timestamp}_${format}`;
    if (timeCache[cacheKey] && Date.now() - timeCache[cacheKey].timestamp < CACHE_DURATION.time) {
        return timeCache[cacheKey].value;
    }
    
    const now = new Date();
    let date;
    let timestampSec;
    
    if (typeof timestamp === 'string') {
        // 处理ISO字符串格式
        date = new Date(timestamp);
        timestampSec = date.getTime() / 1000;
    } else {
        // 处理数字时间戳（秒）
        date = new Date(timestamp * 1000);
        timestampSec = timestamp;
    }
    
    const diff = now.getTime() / 1000 - timestampSec;
    
    let result;
    
    switch (format) {
        case 'relative':
            // 相对时间格式：刚刚、X分钟前、X小时前、X天前
            if (diff < 60) {
                result = typeof i18n !== 'undefined' ? i18n.t('monitor.time.just_now') : '刚刚';
            } else if (diff < 3600) {
                const mins = Math.floor(diff / 60);
                result = typeof i18n !== 'undefined' ? i18n.t('monitor.time.minutes_ago').replace('{n}', mins) : mins + '分钟前';
            } else if (diff < 86400) {
                const hours = Math.floor(diff / 3600);
                result = typeof i18n !== 'undefined' ? i18n.t('monitor.time.hours_ago').replace('{n}', hours) : hours + '小时前';
            } else {
                const days = Math.floor(diff / 86400);
                result = typeof i18n !== 'undefined' ? i18n.t('monitor.time.days_ago').replace('{n}', days) : days + '天前';
            }
            break;
            
        case 'date':
            // 日期格式：今天 HH:MM、昨天 HH:MM、前天 HH:MM、MM-DD
            const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
            const yesterday = new Date(today);
            yesterday.setDate(yesterday.getDate() - 1);
            const dayBeforeYesterday = new Date(today);
            dayBeforeYesterday.setDate(dayBeforeYesterday.getDate() - 2);
            const logDate = new Date(date.getFullYear(), date.getMonth(), date.getDate());
            
            let dayLabel = '';
            if (logDate.getTime() === today.getTime()) {
                dayLabel = typeof i18n !== 'undefined' ? i18n.t('monitor.date.today') : '今天';
            } else if (logDate.getTime() === yesterday.getTime()) {
                dayLabel = typeof i18n !== 'undefined' ? i18n.t('monitor.date.yesterday') : '昨天';
            } else if (logDate.getTime() === dayBeforeYesterday.getTime()) {
                dayLabel = typeof i18n !== 'undefined' ? i18n.t('monitor.time.day_before_yesterday') : '前天';
            } else {
                const month = (date.getMonth() + 1).toString().padStart(2, '0');
                const day = date.getDate().toString().padStart(2, '0');
                dayLabel = `${month}-${day}`;
            }
            
            const hours = date.getHours().toString().padStart(2, '0');
            const minutes = date.getMinutes().toString().padStart(2, '0');
            result = `${dayLabel} ${hours}:${minutes}`;
            break;
            
        case 'datetime':
            // 完整日期时间格式：今天 HH:MM:SS、昨天 HH:MM:SS、前天 HH:MM:SS、MM-DD HH:MM:SS
            const todayFull = new Date(now.getFullYear(), now.getMonth(), now.getDate());
            const yesterdayFull = new Date(todayFull);
            yesterdayFull.setDate(yesterdayFull.getDate() - 1);
            const dayBeforeYesterdayFull = new Date(todayFull);
            dayBeforeYesterdayFull.setDate(dayBeforeYesterdayFull.getDate() - 2);
            const logDateFull = new Date(date.getFullYear(), date.getMonth(), date.getDate());
            
            let dayLabelFull = '';
            if (logDateFull.getTime() === todayFull.getTime()) {
                dayLabelFull = typeof i18n !== 'undefined' ? i18n.t('monitor.date.today') : '今天';
            } else if (logDateFull.getTime() === yesterdayFull.getTime()) {
                dayLabelFull = typeof i18n !== 'undefined' ? i18n.t('monitor.date.yesterday') : '昨天';
            } else if (logDateFull.getTime() === dayBeforeYesterdayFull.getTime()) {
                dayLabelFull = typeof i18n !== 'undefined' ? i18n.t('monitor.time.day_before_yesterday') : '前天';
            } else {
                const month = (date.getMonth() + 1).toString().padStart(2, '0');
                const day = date.getDate().toString().padStart(2, '0');
                dayLabelFull = `${month}-${day}`;
            }
            
            const hoursFull = date.getHours().toString().padStart(2, '0');
            const minutesFull = date.getMinutes().toString().padStart(2, '0');
            const secondsFull = date.getSeconds().toString().padStart(2, '0');
            result = `${dayLabelFull} ${hoursFull}:${minutesFull}:${secondsFull}`;
            break;
            
        default:
            // 默认格式：YYYY-MM-DD HH:MM
            const year = date.getFullYear();
            const month = (date.getMonth() + 1).toString().padStart(2, '0');
            const day = date.getDate().toString().padStart(2, '0');
            const hoursDefault = date.getHours().toString().padStart(2, '0');
            const minutesDefault = date.getMinutes().toString().padStart(2, '0');
            result = `${year}-${month}-${day} ${hoursDefault}:${minutesDefault}`;
    }
    
    // 更新缓存
    timeCache[cacheKey] = {
        value: result,
        timestamp: Date.now()
    };
    
    return result;
}

// 获取状态码描述
function getStatusDescription(statusCode) {
    const statusDescriptions = {
        200: 'OK',
        201: 'Created',
        202: 'Accepted',
        204: 'No Content',
        400: 'Bad Request',
        401: 'Unauthorized',
        403: 'Forbidden',
        404: 'Not Found',
        405: 'Method Not Allowed',
        500: 'Internal Server Error',
        501: 'Not Implemented',
        502: 'Bad Gateway',
        503: 'Service Unavailable'
    };
    return statusDescriptions[statusCode] || '';
}

// 清空告警
async function clearAlerts() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过告警清空');
        return;
    }
    
    try {
        await fetch(`${API_BASE}/alerts/clear`, { method: 'POST' });
        previousAlerts = [];

        unreadAlertsCount = 0;
        unreadErrorAlertsCount = 0;
        updateAlertsBadge();
        updateAlertsButtonState(0);
        checkAlertConditions();
        await fetchAlerts();
        closeAlertsModal();
    } catch (error) {
        console.error('清空告警失败:', error);
    }
}

// Redis 图表实例（合并为单画布双 Y 轴：左轴连接数，右轴缓冲 MB）
let redisCombinedChart = null;

// 初始化 Redis 图表
function initRedisCharts() {
    const ctx = document.getElementById('redis-combined-chart');
    if (!ctx) return;
    const usedLabel = typeof i18n !== 'undefined' ? i18n.t('monitor.chart.used_connections') : '使用连接数';
    const bufLabel = typeof i18n !== 'undefined' ? i18n.t('monitor.chart.buffer_size_mb') : '缓冲大小 (MB)';
    redisCombinedChart = new Chart(ctx, {
        type: 'line',
        data: {
            labels: [],
            datasets: [
                {
                    label: usedLabel,
                    data: [],
                    borderColor: '#1890ff',
                    backgroundColor: 'rgba(24, 144, 255, 0.15)',
                    fill: true,
                    tension: 0.4,
                    pointRadius: 1,
                    yAxisID: 'y'
                },
                {
                    label: bufLabel,
                    data: [],
                    borderColor: '#52c41a',
                    backgroundColor: 'rgba(82, 196, 26, 0.12)',
                    fill: true,
                    tension: 0.4,
                    pointRadius: 1,
                    yAxisID: 'y1'
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            layout: { padding: { top: 0, right: 6, bottom: 4, left: 6 } },
            scales: {
                x: {
                    ticks: { maxTicksLimit: 10, maxRotation: 0, padding: 4, font: { size: 10 } },
                    grid: { display: false }
                },
                y: {
                    type: 'linear',
                    position: 'left',
                    beginAtZero: true,
                    ticks: { color: '#1890ff', font: { size: 10 }, padding: 4 },
                    grid: { color: 'rgba(0,0,0,0.04)' }
                },
                y1: {
                    type: 'linear',
                    position: 'right',
                    beginAtZero: true,
                    ticks: { color: '#52c41a', font: { size: 10 }, padding: 4 },
                    grid: { drawOnChartArea: false }
                }
            },
            plugins: {
                legend: {
                    position: 'top',
                    labels: { usePointStyle: true, padding: 10, font: { size: 11 }, boxWidth: 8 }
                },
                tooltip: { axis: 'y' }
            }
        }
    });
}

// Redis 徽章最近一次健康状态缓存：null=数据未到达，true/false=最近一次 /redis 结果。
// #redis-badge 不挂 data-i18n，语言切换时由 updateRedisBadge() 按此缓存重渲染，
// 避免切换语言瞬间被 i18n 扫描覆盖成静态“检查中”，直到下一次轮询才恢复。
let _redisHealthy = null;

// 按当前语言与缓存状态渲染 Redis 头部徽章
function updateRedisBadge() {
    const redisBadge = document.getElementById('redis-badge');
    if (!redisBadge) return;
    const t = (k, fallback) => typeof i18n !== 'undefined' ? i18n.t(k) : fallback;
    if (_redisHealthy === null) {
        redisBadge.textContent = t('monitor.status.checking', '检查中');
        redisBadge.className = 'badge';
    } else if (_redisHealthy) {
        redisBadge.textContent = t('monitor.metric.healthy', '运行中');
        redisBadge.className = 'badge healthy';
    } else {
        redisBadge.textContent = t('monitor.metric.unhealthy', '异常');
        redisBadge.className = 'badge error';
    }
}

// 更新 Redis 监控显示
function updateRedisDisplay(data) {
    // 更新概览页 Redis 状态指示器（event-redis-status）
    const eventRedisStatus = getElement('event-redis-status');

    if (data.healthy) {
        if (eventRedisStatus) {
            eventRedisStatus.textContent = '🟢';
            eventRedisStatus.className = 'info-value success';
        }
    } else {
        if (eventRedisStatus) {
            eventRedisStatus.textContent = '🔴';
            eventRedisStatus.className = 'info-value error';
        }
    }

    // 头部徽章写入缓存后统一渲染（语言切换时可凭缓存即时重绘）
    _redisHealthy = !!data.healthy;
    updateRedisBadge();
    
    // 更新主机信息
    document.getElementById('redis-address').textContent = `${data.host || '-'}:${data.port || '-'}`;
    document.getElementById('redis-db').textContent = data.db ?? '-';
    
    // 更新连接池信息
    const connUsed = data.connections_used || 0;
    const connMax = data.connections_max || 0;
    const connUsage = data.connection_usage || 0;
    document.getElementById('redis-connections-used').textContent = connUsed;
    document.getElementById('redis-connections-max').textContent = connMax;
    document.getElementById('redis-connection-usage').textContent = connUsage.toFixed(2) + '%';
    // 进度条：宽度=使用率，颜色按阈值切换（>=80% 警告、>=95% 异常）
    const connBar = document.getElementById('redis-connection-bar');
    connBar.style.width = Math.min(connUsage, 100) + '%';
    connBar.className = 'progress-fill' + (connUsage >= 95 ? ' error' : connUsage >= 80 ? ' warning' : '');
    
    // 更新缓冲信息
    const bufUsage = data.buffer_usage || 0;
    document.getElementById('redis-buffer-size').textContent = formatBytes(data.buffer_size || 0);
    document.getElementById('redis-buffer-threshold').textContent = formatBytes(data.buffer_threshold || 0);
    document.getElementById('redis-buffer-usage').textContent = bufUsage.toFixed(2) + '%';
    // 缓冲进度条：宽度=使用率，颜色按阈值切换（>=80% 警告、>=95% 异常）
    const bufBar = document.getElementById('redis-buffer-bar');
    bufBar.style.width = Math.min(bufUsage, 100) + '%';
    bufBar.className = 'progress-fill' + (bufUsage >= 95 ? ' error' : bufUsage >= 80 ? ' warning' : '');
    
    // 更新图表
    updateRedisCharts(data);
}

// 更新 Redis 图表（合并版：单画布双 Y 轴，左连接数 / 右缓冲 MB）
function updateRedisCharts(data) {
    if (!redisCombinedChart) return;
    const now = new Date();
    const timeLabel = `${now.getHours().toString().padStart(2, '0')}:${now.getMinutes().toString().padStart(2, '0')}:${now.getSeconds().toString().padStart(2, '0')}`;
    const bufMB = (data.buffer_size || 0) / (1024 * 1024);

    const chart = redisCombinedChart;
    chart.data.labels.push(timeLabel);
    chart.data.datasets[0].data.push(data.connections_used || 0);
    chart.data.datasets[1].data.push(bufMB);

    if (chart.data.labels.length > 20) {
        chart.data.labels.shift();
        chart.data.datasets[0].data.shift();
        chart.data.datasets[1].data.shift();
    }
    chart.update('none');
}

// 格式化字节大小：B 档取整数，K/M/G/T 档除以 1024 并保留两位小数
function formatBytes(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value <= 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'K', 'M', 'G', 'T'];
    const i = Math.min(sizes.length - 1, Math.floor(Math.log(value) / Math.log(k)));
    // B 档为整数字节，避免出现 “256.00 B”；K 及以上保留两位小数
    const text = i === 0 ? String(Math.round(value)) : (value / Math.pow(k, i)).toFixed(2);
    return text + ' ' + sizes[i];
}

// 数值补零到 2 位小数（整数补 .00，小数位数不足补零）
function pad2(n) {
    if (n == null || isNaN(n)) return '--';
    return Number(n).toFixed(2);
}

// 获取日志
async function fetchLogs() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过日志数据获取');
        return;
    }
    
    try {
        const level = document.getElementById('log-level').value;
        const url = `${API_BASE}/logs?limit=20${level ? `&level=${level}` : ''}`;
        const response = await fetch(url);
        const data = await response.json();
        updateLogsDisplay(data.logs);
    } catch (error) {
        console.error('获取日志失败:', error);
    }
}

// 更新日志显示
function updateLogsDisplay(logs) {
    const listEl = getElement('log-list');

    if (logs.length === 0) {
        listEl.innerHTML = '<div class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_logs') : '暂无日志') + '</div>';
        checkAlertConditions();
        return;
    }

    listEl.innerHTML = logs.map(log => `
        <div class="log-item ${log.level}">
            <div class="log-header">
                <div class="log-level ${log.level}">${log.level === 'warning' ? (typeof i18n !== 'undefined' ? i18n.t('monitor.alert.warning') : '警告') : (typeof i18n !== 'undefined' ? i18n.t('monitor.alert.error') : '错误')}</div>
                <div class="log-info">
                    <span class="log-module">${log.module}</span>
                    <span class="log-time">${formatDateTime(log.timestamp, 'date')}</span>
                </div>
            </div>
            <div class="log-message">${log.message}</div>
            ${log.traceback ? `<div class="log-traceback">${log.traceback}</div>` : ''}
        </div>
    `).join('');
    
    checkAlertConditions();
}

// 更新最后更新时间
function updateLastUpdateTime() {
    const lastUpdateEl = getElement('last-update');
    const now = new Date();
    // 秒数对齐到整 10 秒档位（:00/:10/:20…），使“最后更新”时间显示整齐
    const alignedSec = Math.floor(now.getSeconds() / 10) * 10;
    const timeStr = `${now.getHours().toString().padStart(2, '0')}:${now.getMinutes().toString().padStart(2, '0')}:${alignedSec.toString().padStart(2, '0')}`;
    
    // 添加动画效果
    lastUpdateEl.classList.add('update-flashing');
    
    // 更新时间
    const lastUpdateText = typeof i18n !== 'undefined' ? i18n.t('monitor.other.last_update') : '最后更新';
    lastUpdateEl.textContent = `${lastUpdateText}  ${timeStr}`;
    
    // 1秒后移除动画效果
    setTimeout(() => {
        lastUpdateEl.classList.remove('update-flashing');
    }, 1000);
}

// 页面切换逻辑
let currentPage = 'overview';
// 标记是否需要将请求标记为已读
let shouldMarkAPIRequestsAsRead = false;
let shouldMarkOutboundRequestsAsRead = false;

document.addEventListener('DOMContentLoaded', () => {
    initNavigation();
});

function initNavigation() {
    const navItems = document.querySelectorAll('.nav-item');
    navItems.forEach(item => {
        item.addEventListener('click', (e) => {
            e.preventDefault();
            const page = item.getAttribute('data-page');
            switchPage(page);
        });
    });
}

// scheduler 页签独立快速轮询：页面停留在定时任务页时每 2 秒刷新一次，
// 让「执行中 Ns」徽章/按钮 disable 实时反映后端 _running_job_ids 状态，不必等主刷新循环或手动刷新
// （声明在 switchPage 之前，避免 TDZ 导致页面切换中断）
let _schedulerFastPollTimer = null;
function ensureSchedulerFastPoll() {
    if (typeof currentPage === 'undefined' || currentPage !== 'scheduler') {
        if (_schedulerFastPollTimer) {
            clearInterval(_schedulerFastPollTimer);
            _schedulerFastPollTimer = null;
        }
        return;
    }
    if (_schedulerFastPollTimer) return;  // 已在轮询
    _schedulerFastPollTimer = setInterval(() => {
        if (typeof fetchSchedulerPage === 'function') fetchSchedulerPage();
    }, 2000);
}

function switchPage(pageName) {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过页面切换时的数据刷新');
        return;
    }
    
    // 处理接收请求和发送请求的特殊逻辑，即使是当前页面也需要执行
    if (pageName === 'api-requests') {
        shouldMarkAPIRequestsAsRead = true;
        fetchAPIRequests();
    } else if (pageName === 'outbound-requests') {
        shouldMarkOutboundRequestsAsRead = true;
        fetchOutboundRequests();
    }
    
    // 如果是当前页面，只处理数据刷新和角标逻辑，不切换页面显示
    if (currentPage === pageName) return;
    
    currentPage = pageName;
    
    document.querySelectorAll('.nav-item').forEach(item => {
        item.classList.remove('active');
        if (item.getAttribute('data-page') === pageName) {
            item.classList.add('active');
        }
    });
    
    document.querySelectorAll('.page-content').forEach(page => {
        page.classList.remove('active');
    });
    
    const targetPage = document.getElementById(`page-${pageName}`);
    if (targetPage) {
        targetPage.classList.add('active');
    }
    
    // 处理其他页面的逻辑
    if (pageName === 'database') {
        fetchDatabaseDetail();
        // MySQL 服务端实例指标（窗口差分状态 + digest 双榜 + 趋势图）
        refreshDbServerOnPage();
    } else if (pageName === 'scheduler') {
        fetchSchedulerPage();
        ensureSchedulerFastPoll();  // 启动快速轮询（离开页签时自动停止）
    } else if (pageName === 'event-helpers') {
        fetchEventStats();
        fetchEventHelpers();
        fetchDeadLetterStats();
        fetchBinlogListenerStatus();
    } else if (pageName === 'logs') {
        fetchLogsPage();
    } else if (pageName === 'audit') {
        loadAuditLogs();
    }

    // 统一校准快速轮询：进入 scheduler 页签启动，离开则停止（内部按 currentPage 判断）
    ensureSchedulerFastPoll();
}


// ========== 操作审计页签 ==========

async function loadAuditLogs() {
    const actor = document.getElementById('audit-filter-actor').value.trim();
    const status = document.getElementById('audit-filter-status').value;
    const tbody = document.getElementById('audit-tbody');
    const meta = document.getElementById('audit-meta');
    tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; color:#6b7280;">加载中…</td></tr>';
    try {
        const params = new URLSearchParams();
        if (actor) params.set('actor', actor);
        if (status && status !== '0') params.set('status', status);
        // 审计是敏感数据（用户名/IP/操作轨迹），后端路由级要求 token，走 DbAdminAuth.fetch
        const resp = await DbAdminAuth.fetch(`/monitor/api/audit/logs?${params.toString()}`);
        const data = await resp.json();
        if (!data.success || !data.rows || data.rows.length === 0) {
            tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; color:#6b7280;">暂无记录</td></tr>';
            meta.textContent = '共 0 条';
            return;
        }
        // 所有入库字段一律 escapeHtml：path/detail 可能来自攻击者可控的 URL（存储型 XSS 防线）
        tbody.innerHTML = data.rows.map((r, i) => {
            const methodClass = escapeHtml((r.method || '').toLowerCase());
            const statusClass = r.status >= 400 ? 'error' : (r.status >= 300 ? 'warning' : 'success');
            return `<tr>
                <td class="font-mono" style="text-align:center;">${i + 1}</td>
                <td class="font-mono" style="white-space:nowrap;">${escapeHtml(r.ts || '')}</td>
                <td class="font-mono"><strong>${escapeHtml(r.actor || '')}</strong></td>
                <td style="text-align:center;"><span class="api-method ${methodClass}">${escapeHtml(r.method || '')}</span></td>
                <td class="font-mono" style="font-size:12px; max-width:30%; word-break:break-all;">${escapeHtml(r.path || '')}</td>
                <td><span class="api-status ${statusClass}">${escapeHtml(String(r.status ?? ''))}</span></td>
                <td class="font-mono" style="font-size:12px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(r.ip || '-')}</td>
                <td style="font-size:12px; color:#6b7280;">${escapeHtml(r.detail || '')}</td>
            </tr>`;
        }).join('');
        meta.textContent = `共 ${data.total} 条，第 ${data.page} 页`;
    } catch (e) {
        if (e.code === 'unauthorized') {
            tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; color:#6b7280;">需登录 db-admin 账号后查看</td></tr>';
            return;
        }
        tbody.innerHTML = `<tr><td colspan="8" style="text-align:center; color:#dc2626;">加载失败: ${escapeHtml(e.message || String(e))}</td></tr>`;
    }
}



// 获取事件统计数据
async function fetchEventStats() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过事件统计数据获取');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/events`);
        const data = await response.json();
        updateEventStatsDisplay(data);
    } catch (error) {
        console.error('获取事件统计失败:', error);
    }
}

// 获取binlog listener状态
async function fetchBinlogListenerStatus() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过Binlog listener状态获取');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/binlog-listener`);
        const data = await response.json();
        updateBinlogListenerDisplay(data);
    } catch (error) {
        console.error('获取Binlog listener状态失败:', error);
    }
}

// 获取事件辅助模块数据
async function fetchEventHelpers() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过事件辅助模块数据获取');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/event-helpers`);
        const data = await response.json();
        updateEventHelpersDisplay(data);
    } catch (error) {
        console.error('获取事件辅助模块数据失败:', error);
    }
}

// 更新事件统计显示
function updateEventStatsDisplay(data) {
    const eventStats = data.event_stats || {};
    const summary = data.summary || {};
    
    document.getElementById('events-total-received').textContent = summary.total_received || 0;
    document.getElementById('events-total-processed').textContent = summary.total_processed || 0;
    document.getElementById('events-total-failed').textContent = summary.total_failed || 0;
    document.getElementById('events-total-pending').textContent = summary.total_pending || 0;
    document.getElementById('events-success-rate').textContent = (summary.overall_success_rate || 0).toFixed(1) + '%';
    document.getElementById('events-active-types').textContent = `${summary.active_event_types || 0} / ${summary.total_event_types || 0}`;
    
    const tbodyEl = document.getElementById('events-tbody');
    
    if (Object.keys(eventStats).length === 0) {
        tbodyEl.innerHTML = '<tr><td colspan="11" class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_events') : '暂无事件统计') + '</td></tr>';
        return;
    }
    
        tbodyEl.innerHTML = Object.entries(eventStats).map(([eventType, stats]) => {
        const status = getEventStatus(stats);
        const normalText = typeof i18n !== 'undefined' ? i18n.t('monitor.alert.normal') : '正常';
        const warningText = typeof i18n !== 'undefined' ? i18n.t('monitor.alert.warning') : '警告';
        const statusClass = status === normalText ? 'healthy' : status === warningText ? 'warning' : 'error';
        
        let lastActivity = '-';
        if (stats.last_activity_time) {
            lastActivity = formatDateTime(stats.last_activity_time, 'relative');
        }
        
        const successRate = stats.success_rate || 0;
        const avgLatency = stats.avg_processing_latency || 0;
        
        return `
        <tr>
            <td>${stats.description || eventType}</td>
            <td>${stats.total_received || 0}</td>
            <td>${stats.pending_count || 0}</td>
            <td>${stats.total_processed || 0}</td>
            <td>${stats.total_failed || 0}</td>
            <td>${successRate.toFixed(1)}%</td>
            <td>${avgLatency.toFixed(1)}ms</td>
            <td>${stats.current_buffer_size || 0} / ${stats.batch_size || 0}</td>
            <td>${lastActivity}</td>
            <td><span class="badge ${statusClass}">${status}</span></td>
            <td>
                <button class="btn btn-small" onclick="flushEvent('${eventType}')">${typeof i18n !== 'undefined' ? i18n.t('monitor.btn.refresh') : '刷新'}</button>
            </td>
        </tr>
        `;
    }).join('');
}

// 更新binlog listener状态显示
function updateBinlogListenerDisplay(data) {
    const listener = data.binlog_listener || {};
    
    // 显示背压监控信息
    document.getElementById('backpressure-summary').style.display = 'block';
    document.getElementById('backpressure-pending').style.display = 'block';
    document.getElementById('backpressure-percent').style.display = 'block';
    document.getElementById('event-loop-status').style.display = 'block';
    
    const pendingCount = listener.pending_events || 0;
    const threshold = listener.backpressure_threshold || 10000;
    const percent = listener.backpressure_percent || 0;
    
    document.getElementById('backpressure-pending-count').textContent = pendingCount;
    document.getElementById('backpressure-usage').textContent = percent.toFixed(1) + '%';
    
    // 根据背压状态设置颜色
    let statusEmoji = '🟢';
    let statusClass = 'healthy';
    
    if (percent >= 100) {
        statusEmoji = '🔴';
        statusClass = 'error';
    } else if (percent >= 75) {
        statusEmoji = '🟡';
        statusClass = 'warning';
    }
    
    const statusEl = document.getElementById('backpressure-status');
    statusEl.textContent = statusEmoji;
    statusEl.className = 'summary-value ' + statusClass;
    
    // 更新事件循环健康状态
    const eventLoopHealthy = listener.event_loop_healthy;
    const eventLoopEl = document.getElementById('event-loop-health');
    if (eventLoopHealthy === true) {
        eventLoopEl.textContent = '🟢';
        eventLoopEl.className = 'summary-value healthy';
    } else if (eventLoopHealthy === false) {
        eventLoopEl.textContent = '🔴';
        eventLoopEl.className = 'summary-value error';
    } else {
        eventLoopEl.textContent = '⚪';
        eventLoopEl.className = 'summary-value';
    }
}

// 获取事件状态
function getEventStatus(stats) {
    const pending = stats.pending_count || 0;
    const batchSize = stats.batch_size || 10000;
    const successRate = stats.success_rate || 100;
    
    if (pending >= batchSize * 5 || successRate < 80) {
        return typeof i18n !== 'undefined' ? i18n.t('monitor.metric.unhealthy') : '异常';
    } else if (pending >= batchSize * 2 || successRate < 95) {
        return typeof i18n !== 'undefined' ? i18n.t('monitor.alert.warning') : '警告';
    }
    return typeof i18n !== 'undefined' ? i18n.t('monitor.alert.normal') : '正常';
}

// 刷新事件统计
function refreshEventStats() {
    fetchEventStats();
}

// 刷新所有事件
async function flushAllEvents() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过事件刷新');
        return;
    }
    
    try {
        await fetch(`${API_BASE}/events/flush`, { method: 'POST' });
        fetchEventStats();
    } catch (error) {
        console.error('刷新事件失败:', error);
    }
}

// 刷新指定事件
async function flushEvent(eventType) {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过指定事件刷新');
        return;
    }
    
    try {
        await fetch(`${API_BASE}/events/flush?event_type=${encodeURIComponent(eventType)}`, { method: 'POST' });
        fetchEventStats();
    } catch (error) {
        console.error('刷新事件失败:', error);
    }
}

// 重置事件统计
async function resetEventStats() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过事件统计重置');
        return;
    }
    
    const confirmMsg = typeof i18n !== 'undefined' ? i18n.t('monitor.reset_stats_confirm') : '确定要重置所有事件统计吗？';
    if (!confirm(confirmMsg)) {
        return;
    }
    try {
        await fetch(`${API_BASE}/events/reset-stats`, { method: 'POST' });
        fetchEventStats();
    } catch (error) {
        console.error('重置事件统计失败:', error);
    }
}

// 数据库详情页面
async function fetchDatabaseDetail() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过数据库详情数据获取');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/database`);
        const data = await response.json();
        _dbDetailData = data;
        updateDatabaseDetailDisplay(data);
        // SQL 监控两个时间窗口同时刷新，保持 tab 切换即时
        await Promise.all([fetchDbQueryStats('24h'), fetchDbQueryStats('all')]);

    } catch (error) {
        console.error('获取数据库详情失败:', error);
    }
}

const SQL_LIST_REFRESH_INTERVAL = 10000;
let _slowQueryRefreshTimer = null;
let _recentQueryRefreshTimer = null;

function _scheduleSlowQueryRefresh() {
    _slowQueryRefreshTimer = setTimeout(async () => {
        await fetchDbSlowQueries();
        _scheduleSlowQueryRefresh();
    }, SQL_LIST_REFRESH_INTERVAL);
}
function _scheduleRecentQueryRefresh() {
    _recentQueryRefreshTimer = setTimeout(async () => {
        await fetchDbRecentQueries();
        _scheduleRecentQueryRefresh();
    }, SQL_LIST_REFRESH_INTERVAL);
}

function openSlowQueryModal() {
    const m = document.getElementById('sql-slow-modal');
    if (m) m.style.display = 'flex';
    fetchDbSlowQueries();
    if (_slowQueryRefreshTimer) clearTimeout(_slowQueryRefreshTimer);
    _scheduleSlowQueryRefresh();
}
function closeSlowQueryModal() {
    const m = document.getElementById('sql-slow-modal');
    if (m) m.style.display = 'none';
    if (_slowQueryRefreshTimer) { clearTimeout(_slowQueryRefreshTimer); _slowQueryRefreshTimer = null; }
}
function openRecentQueryModal() {
    const m = document.getElementById('sql-recent-modal');
    if (m) m.style.display = 'flex';
    fetchDbRecentQueries();
    if (_recentQueryRefreshTimer) clearTimeout(_recentQueryRefreshTimer);
    _scheduleRecentQueryRefresh();
}
function openErrorQueryModal() {
    // 从「错误数」指标进入：预勾选「仅错误」筛选，让列表直接呈现错误记录
    const chk = document.getElementById('sql-recent-error-filter');
    if (chk) chk.checked = true;
    openRecentQueryModal();
}
function closeRecentQueryModal() {
    const m = document.getElementById('sql-recent-modal');
    if (m) m.style.display = 'none';
    if (_recentQueryRefreshTimer) { clearTimeout(_recentQueryRefreshTimer); _recentQueryRefreshTimer = null; }
}

async function fetchDbSlowQueries() {
    try {
        const response = await fetch(`${API_BASE}/database/query/slow?limit=10`);
        const data = await response.json();
        updateSqlSlowList(data);
    } catch (error) {
        console.error('获取慢查询列表失败:', error);
    }
}

// SQL 监控时间跨度 tab：'24h' | 'all'；默认 24h（与 digest "近24h告警候选" 主动态对齐）
let _sqlOpWindow = '24h';
// 缓存两份 stats（分别对应 24h / all 拉到的原始后端响应），切 tab 即时切换，不发请求
let _sqlOpWindowCache = { '24h': null, all: null };
// 上一次 fetch 正在请求的窗口，防止并发重复请求
let _sqlOpWindowFetching = { '24h': false, all: false };

function _sqlOpSinceTs(window) {
    if (window === '24h') return Math.floor(Date.now() / 1000) - 24 * 3600;
    return null;
}

/** 操作分布表折叠/展开切换：默认折叠（HTML 已设 display:none），点击标题行切换 */
function toggleSqlOpTable() {
    const wrap = document.getElementById('sql-op-table-wrap');
    const arrow = document.getElementById('sql-op-collapse-arrow');
    if (!wrap || !arrow) return;
    const collapsed = wrap.style.display === 'none';
    wrap.style.display = collapsed ? '' : 'none';
    arrow.textContent = collapsed ? '▼' : '▶';
}

/** 切换 SQL 监控时间跨度 tab：缓存命中 → 立即切换；未命中 → 异步请求后再切换 */
async function switchSqlOpWindow(window) {
    if (!['24h', 'all'].includes(window)) return;
    _sqlOpWindow = window;
    // tab 激活态切换
    ['24h', 'all'].forEach((w) => {
        const el = document.getElementById(`sql-op-tab-${w}`);
        if (el) el.classList.toggle('active', w === window);
    });

    // 先渲染缓存里的（若有），保证响应即时
    const cached = _sqlOpWindowCache[window];
    if (cached) {
        updateSqlMonitorSummary(cached);
        return;
    }
    // 没有缓存 → 发起请求（只发当前 tab 所需 since_ts）
    await fetchDbQueryStats(window);
}

async function fetchDbQueryStats(window) {
    if (_sqlOpWindowFetching[window]) return; // 已有同窗口请求在飞
    _sqlOpWindowFetching[window] = true;
    try {
        const sinceTs = _sqlOpSinceTs(window);
        const url = sinceTs !== null
            ? `${API_BASE}/database/query/stats?since_ts=${sinceTs}`
            : `${API_BASE}/database/query/stats`;
        const response = await fetch(url);
        const data = await response.json();
        // 存入窗口缓存；同时更新当前激活的窗口
        _sqlOpWindowCache[window] = data;
        if (_sqlOpWindow === window) {
            updateSqlMonitorSummary(data);
        } else {
            // 后台静默刷新另一窗口的缓存；当前激活的不直接用它
            // （badge 已移除，无需额外刷新）
        }
    } catch (error) {
        console.error(`获取 SQL 监控统计 [${window}] 失败:`, error);
    } finally {
        _sqlOpWindowFetching[window] = false;
    }
}

function _renderSqlOpRows(rawStats) {
    const tbody = document.getElementById('sql-operation-tbody');
    const emptyEl = document.getElementById('sql-op-empty');
    if (!tbody) return;

    if (!rawStats || !rawStats.length) {
        tbody.innerHTML = '';
        if (emptyEl) emptyEl.style.display = 'block';
        return;
    }
    if (emptyEl) emptyEl.style.display = 'none';

    tbody.innerHTML = rawStats.map((s) => `<tr>
        <td>${escapeHtml(s.operation || '')}</td>
        <td>${escapeHtml(s.connection || '')}</td>
        <td>${s.count || 0}</td>
        <td>${((s.avg_time || 0) * 1000).toFixed(1)}ms</td>
        <td>${((s.max_time || 0) * 1000).toFixed(1)}ms</td>
        <td style="color:${(s.slow || 0) > 0 ? '#ef4444' : ''}">${s.slow || 0}</td>
        <td style="color:${(s.errors || 0) > 0 ? '#ef4444' : ''}">${s.errors || 0}</td>
    </tr>`).join('');
}

function updateSqlMonitorSummary(data) {
    if (!data) return;
    if (Array.isArray(data.connections)) {
        const select = document.getElementById('sql-recent-connection-filter');
        if (select) {
            const prevValue = select.value;
            const allConn = typeof i18n !== 'undefined' ? i18n.t('monitor.button.all_connections') : '全部连接';
            select.innerHTML = `<option value="">${escapeHtml(allConn)}</option>` +
                data.connections.map(c => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
            if (data.connections.includes(prevValue)) select.value = prevValue;
        }
    }
    const stats = data.stats || [];
    const totalCount = data.total_count || 0;
    const slowCount = data.slow_count || 0;
    const errorCount = data.error_count || 0;
    const totalEl = document.getElementById('sql-total-count');
    const slowEl = document.getElementById('sql-slow-count');
    const errEl = document.getElementById('sql-error-count');
    const thrNoteEl = document.getElementById('sql-slow-threshold-note');
    if (totalEl) {
        // total_count / slow_count / error_count 现在由后端窗口增量采样点重算，
        // 不受 deque maxlen=2000 封顶，也不受 DB_QUERY_LOG_ALL=false 的子集影响。
        totalEl.textContent = totalCount;
        totalEl.title = '';
        totalEl.classList.remove('metric-value--note');
    }
    if (slowEl) slowEl.textContent = slowCount;
    if (errEl) errEl.textContent = errorCount;
    if (thrNoteEl) {
        const label = typeof i18n !== 'undefined' ? i18n.t('monitor.metric.slow_threshold') : '慢查询阈值';
        thrNoteEl.textContent = `${label}: ${(data.slow_threshold || 1.0)}s`;
    }

    // 渲染表格：直接用当前窗口的原始 stats（后端已按 since 过滤好）
    _renderSqlOpRows(stats);
}

function updateSqlSlowList(data) {
    const tbody = document.getElementById('sql-slow-tbody');
    if (!tbody) return;

    // 缓存慢查询数据供展开详情使用
    _slowAllRecords = Array.isArray(data) ? data : [];

    if (!data || !data.length) {
        const noSlow = typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_slow_queries') : '暂无慢查询';
        tbody.innerHTML = `<tr><td colspan="6" class="empty-state">${noSlow}</td></tr>`;
        return;
    }
    tbody.innerHTML = data.map((r, idx) => `<tr data-row-idx="${idx}" onclick="toggleSlowRowDetail(${idx})" style="cursor:pointer;">
        <td>${new Date((r.timestamp || 0) * 1000).toLocaleString()}</td>
        <td>${escapeHtml(r.connection || '')}</td>
        <td>${escapeHtml(r.operation || '')}</td>
        <td style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(r.object || '')}">${escapeHtml(r.object || '')}</td>
        <td style="color:#ef4444;font-weight:bold;">${((r.duration || 0) * 1000).toFixed(0)}ms</td>
        <td style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(r.sql_rendered || r.sql || '')}"><code class="language-sql">${escapeHtml(r.sql_rendered || r.sql || '')}</code></td>
    </tr>`).join('');
    if (typeof Prism !== 'undefined' && Prism.languages.sql) {
        tbody.querySelectorAll('code.language-sql').forEach(b => { try { Prism.highlightElement(b); } catch (e) {} });
    }
}

// ========== 最近查询列表 ==========
let _recentLimit = 50;
let _expandedRecentRowIdx = null;
let _recentFilterDebounceTimer = null;
let _deadlockDbMap = {};
let _dbDetailData = null;
let _recentAllRecords = [];
let _slowAllRecords = [];
let _expandedSlowRowIdx = null;

async function fetchDbRecentQueries() {
    const tbody = document.getElementById('sql-recent-tbody');
    try {
        const params = new URLSearchParams();
        params.set('limit', _recentLimit);
        const op = document.getElementById('sql-recent-operation-filter')?.value || '';
        const conn = document.getElementById('sql-recent-connection-filter')?.value || '';
        const slow = document.getElementById('sql-recent-slow-filter')?.checked || false;
        const error = document.getElementById('sql-recent-error-filter')?.checked || false;
        if (op) params.set('operation', op);
        if (conn) params.set('connection', conn);
        if (slow) params.set('slow', 'true');
        if (error) params.set('error', 'true');

        const response = await fetch(`${API_BASE}/database/query/recent?${params.toString()}`);
        const data = await response.json();
        _recentAllRecords = Array.isArray(data) ? data : [];


        updateSqlRecentList(_recentAllRecords);

        const loadMoreBtn = document.getElementById('sql-recent-load-more');
        const noMoreSpan = document.getElementById('sql-recent-no-more');
        const noMore = _recentAllRecords.length < _recentLimit || _recentLimit >= 1000;
        if (loadMoreBtn) loadMoreBtn.disabled = noMore;
        if (loadMoreBtn) loadMoreBtn.style.display = noMore ? 'none' : '';
        if (noMoreSpan) noMoreSpan.style.display = noMore ? '' : 'none';
    } catch (error) {
        console.error('获取最近查询列表失败:', error);
        if (tbody) {
            const failed = typeof i18n !== 'undefined' ? i18n.t('monitor.status.load_failed') : '加载失败';
            tbody.innerHTML = `<tr><td colspan="6" class="empty-state">${failed}</td></tr>`;
        }
    }
}


function updateSqlRecentList(records) {
    const tbody = document.getElementById('sql-recent-tbody');
    if (!tbody) return;
    _expandedRecentRowIdx = null;
    if (!records || !records.length) {
        const noData = typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_data') : '暂无数据';
        tbody.innerHTML = `<tr><td colspan="7" class="empty-state">${noData}</td></tr>`;
        return;
    }
    tbody.innerHTML = records.map((r, idx) => `<tr data-row-idx="${idx}" onclick="toggleRecentRowDetail(${idx})" style="cursor:pointer;">
        <td>${new Date((r.timestamp || 0) * 1000).toLocaleString()}</td>
        <td>${escapeHtml(r.connection || '')}</td>
        <td>${escapeHtml(r.operation || '')}</td>
        <td style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(r.object || '')}">${escapeHtml(r.object || '')}</td>
        <td style="color:${(r.isSlow || r.is_slow) ? '#f59e0b' : (r.success === false ? '#ef4444' : '')};font-weight:${(r.isSlow || r.is_slow) || r.success === false ? 'bold' : 'normal'};">${((r.duration || 0) * 1000).toFixed(0)}ms</td>
        <td>${formatRecentStatus(r).text}</td>
        <td style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(r.sql_rendered || r.sql || '')}"><code class="language-sql">${escapeHtml(r.sql_rendered || r.sql || '')}</code></td>
    </tr>`).join('');
    if (typeof Prism !== 'undefined' && Prism.languages.sql) {
        tbody.querySelectorAll('code.language-sql').forEach(b => { try { Prism.highlightElement(b); } catch (e) {} });
    }
}

function formatRecentStatus(record) {
    if (record.success === false) {
        return { text: '🔴' };
    }
    if (record.isSlow || record.is_slow) {
        return { text: '🟡' };
    }
    return { text: '🟢' };
}


function toggleRecentRowDetail(rowIdx) {
    const existingDetail = document.querySelector('#sql-recent-tbody tr.recent-detail-row');
    if (existingDetail) existingDetail.remove();

    if (_expandedRecentRowIdx === rowIdx) {
        _expandedRecentRowIdx = null;
        return;
    }

    const row = document.querySelector(`#sql-recent-tbody tr[data-row-idx="${rowIdx}"]`);
    if (!row) return;
    const record = _recentAllRecords[rowIdx];
    if (!record) return;
    row.insertAdjacentHTML('afterend', renderRecentDetailRow(record, 7));
    _expandedRecentRowIdx = rowIdx;
    if (typeof Prism !== 'undefined' && Prism.languages.sql) {
        const code = document.querySelector('#sql-recent-tbody tr.recent-detail-row code.language-sql');
        if (code) { try { Prism.highlightElement(code); } catch (e) {} }
    }
}

/** 慢查询列表展开/收起详情行（复用 renderRecentDetailRow，colspan=6） */
function toggleSlowRowDetail(rowIdx) {
    const existingDetail = document.querySelector('#sql-slow-tbody tr.recent-detail-row');
    if (existingDetail) existingDetail.remove();

    if (_expandedSlowRowIdx === rowIdx) {
        _expandedSlowRowIdx = null;
        return;
    }

    const row = document.querySelector(`#sql-slow-tbody tr[data-row-idx="${rowIdx}"]`);
    if (!row) return;
    const record = _slowAllRecords[rowIdx];
    if (!record) return;
    row.insertAdjacentHTML('afterend', renderRecentDetailRow(record, 6));
    _expandedSlowRowIdx = rowIdx;
    if (typeof Prism !== 'undefined' && Prism.languages.sql) {
        const code = document.querySelector('#sql-slow-tbody tr.recent-detail-row code.language-sql');
        if (code) { try { Prism.highlightElement(code); } catch (e) {} }
    }
}

function renderRecentDetailRow(record, colspan) {
    colspan = colspan || 7;
    const t = (k, fallback) => typeof i18n !== 'undefined' ? i18n.t(k) : fallback;
    const none = t('monitor.label.placeholder_none', '-');
    const noStack = t('monitor.label.no_stack', '无调用栈');
    const paramsLabel = t('monitor.label.params', '参数');
    const durationLabel = t('monitor.label.duration', '耗时');
    const affectedLabel = t('monitor.label.affected', '影响行数');
    const stackLabel = t('monitor.label.stack', '调用栈');
    const sqlLabel = t('monitor.col.sql', 'SQL');

    const params = record.params ? escapeHtml(String(record.params)) : none;
    const affected = (record.affected !== null && record.affected !== undefined) ? record.affected : none;
    const stack = record.stack ? `<pre style="white-space:pre-wrap;max-height:200px;overflow-y:auto;background:#f5f5f5;padding:8px;border-radius:4px;">${escapeHtml(record.stack)}</pre>` : noStack;

    return `<tr class="recent-detail-row"><td colspan="${colspan}" style="background:#fafafa;padding:12px;">
        <div style="margin-bottom:8px;"><strong>${sqlLabel}:</strong><pre style="white-space:pre-wrap;max-height:300px;overflow-y:auto;overflow-x:auto;background:#f5f5f5;padding:8px;border-radius:4px;word-break:break-all;"><code class="language-sql" style="white-space:pre-wrap;word-break:break-all;">${escapeHtml(record.sql_rendered || record.sql || '')}</code></pre></div>
        <div style="display:flex;flex-direction:column;gap:8px;">
            <div><strong>${paramsLabel}:</strong> ${params}</div>
            <div><strong>${durationLabel}:</strong> ${((record.duration || 0) * 1000).toFixed(0)}ms</div>
            <div><strong>${affectedLabel}:</strong> ${affected}</div>
        </div>
        <div style="margin-top:8px;"><strong>${stackLabel}:</strong> ${stack}</div>
    </td></tr>`;
}

function applyRecentFilters() {

    debounceFetchRecent(400);
}

function debounceFetchRecent(delay = 400) {
    if (_recentFilterDebounceTimer) clearTimeout(_recentFilterDebounceTimer);
    _recentFilterDebounceTimer = setTimeout(() => {
        fetchDbRecentQueries();
        _recentFilterDebounceTimer = null;
    }, delay);
}

function resetRecentFilters() {
    const opFilter = document.getElementById('sql-recent-operation-filter');
    const connFilter = document.getElementById('sql-recent-connection-filter');
    const slowFilter = document.getElementById('sql-recent-slow-filter');
    const errorFilter = document.getElementById('sql-recent-error-filter');
    if (opFilter) opFilter.value = '';
    if (connFilter) connFilter.value = '';
    if (slowFilter) slowFilter.checked = false;
    if (errorFilter) errorFilter.checked = false;
    _recentLimit = 50;
    fetchDbRecentQueries();
}

function loadMoreRecent() {
    _recentLimit = Math.min(1000, _recentLimit + 50);
    fetchDbRecentQueries();
}

// 数据库页头部合并徽章：账套连接健康 + 死锁/熔断状态融合为一枚，颜色取更严重级别。
// 注意：徽章的 warning/error 可能来自死锁/熔断；全局告警口径请读 _dbDetailHealth，勿读本徽章 class。
function updateDbDetailMergedBadge() {
    const el = document.getElementById('db-detail-badge');
    if (!el) return;
    const t = (k, fallback) => typeof i18n !== 'undefined' ? i18n.t(k) : fallback;
    const health = _dbDetailHealth || { ready: false, unhealthy: 0, total: 0 };
    const dl = _deadlockSummary;

    const dbReady = !!(health.ready && health.total > 0);
    const dbAbnormal = dbReady && Number(health.unhealthy || 0) > 0;
    // 账套异常时旧逻辑会把死锁徽章置为“-”（死锁状态不可用），保留该语义，不展示未经证实的死锁状态
    const dlReady = !!dl && !dbAbnormal;

    // 两份数据都未就绪：保持中性“检查中”
    if (!dbReady && !dlReady) {
        el.className = 'badge';
        el.textContent = t('monitor.status.checking', '检查中');
        el.title = '';
        return;
    }

    // 级别 0=healthy / 1=warning / 2=error，账套异常、熔断、死锁取更严重者
    let level = 0;
    const segments = [];
    const tipLines = [];

    if (dbReady) {
        const dbLabel = dbAbnormal
            ? t('monitor.metric.unhealthy', '异常')
            : t('monitor.metric.healthy', '运行中');
        segments.push(dbLabel);
        if (dbAbnormal) level = 2;
        const shownCount = dbAbnormal
            ? Number(health.unhealthy || 0)
            : Math.max(0, health.total - Number(health.unhealthy || 0));
        tipLines.push(t('monitor.card.db_status', '账套状态')
            + ': ' + dbLabel + ' ' + shownCount + '/' + health.total);
    }

    if (dbAbnormal) {
        const na = t('monitor.status.deadlock_n_a', '-');
        segments.push(na);
        tipLines.push(t('monitor.col.deadlock_count', '死锁次数') + ': ' + na);
    } else if (dl) {
        const totalDeadlocks = Number(dl.total_deadlocks || 0);
        const circuitOpenCount = Number(dl.circuit_open_count || 0);
        let dlLabel;
        if (circuitOpenCount > 0) {
            dlLabel = t('monitor.status.circuit_open_badge', '熔断中');
            level = Math.max(level, 2);
        } else if (totalDeadlocks > 0) {
            dlLabel = t('monitor.status.has_deadlock_badge', '有死锁');
            level = Math.max(level, 1);
        } else {
            dlLabel = t('monitor.status.circuit_normal_badge', '无死锁');
        }
        segments.push(dlLabel);
        let dlTip = t('monitor.col.deadlock_count', '死锁次数') + ': ' + totalDeadlocks;
        if (circuitOpenCount > 0) {
            dlTip += ' · ' + t('monitor.status.circuit_open_badge', '熔断中') + ': ' + circuitOpenCount;
        }
        tipLines.push(dlTip);
    }

    const cls = level === 2 ? 'error' : (level === 1 ? 'warning' : 'healthy');
    el.className = 'badge ' + cls;
    el.textContent = segments.join(' · ');
    el.title = tipLines.join('\n');
}

function updateDatabaseDetailDisplay(data) {
    const tbodyEl = document.getElementById('db-detail-tbody');
    const connections = data.connections || {};
    const dbConnections = connections.connections || {};
    const pools = data.pool?.pools || {};
    const mainDb = data.main_db;
    
    const summary = connections.summary || {};
    // 账套健康写入缓存，由 #db-detail-badge 合并渲染（死锁/熔断段由 updateDeadlockDisplay 汇入）
    _dbDetailHealth = {
        ready: true,
        unhealthy: Number(summary.unhealthy || 0),
        total: Object.keys(dbConnections).length
    };
    updateDbDetailMergedBadge();

    if (Object.keys(dbConnections).length === 0) {
        tbodyEl.innerHTML = '<tr><td colspan="16" class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_db_connections') : '暂无数据库连接') + '</td></tr>';
        checkAlertConditions();
        return;
    }
    
    // 更新数据库页签的红点角标
    const databaseBadge = document.getElementById('database-badge');
    if (databaseBadge) {
        databaseBadge.style.display = summary.unhealthy > 0 ? 'inline-block' : 'none';
    }
    
    tbodyEl.innerHTML = Object.entries(dbConnections).map(([name, status]) => {
        const pool = pools[name] || {};
        const stats = pool.stats || {};
        
        let connectionUsagePercent = 0;
        if (pool.used_connections && pool.max_size) {
            connectionUsagePercent = Math.round((pool.used_connections / pool.max_size) * 100);
        }
        
        const lastCheckAttr = status.last_check ? `data-last-check="${status.last_check}"` : '';
        
        return `
        <tr>
            <td>${name === mainDb ? 'Ⓜ️ ' + name : name}</td>
            <td class="status-${status.healthy ? 'healthy' : 'error'}">
                ${status.healthy ? '🟢' : '🔴'}
            </td>
            <td class="last-check-cell" ${lastCheckAttr}>${status.last_check ? _formatRelativeTime(status.last_check) : '-'}</td>
            <td>${pool.current_size !== undefined ? pool.current_size : '-'}</td>
            <td>${pool.max_size !== undefined ? pool.max_size : '-'}</td>
            <td>${pool.min_size !== undefined ? pool.min_size : '-'}</td>
            <td>${pool.idle_connections !== undefined ? pool.idle_connections : '-'}</td>
            <td>${pool.used_connections !== undefined ? pool.used_connections : '-'}</td>
            <td>
                ${pool.max_size ? `
                <div class="progress-bar">
                    <div class="progress-fill ${connectionUsagePercent >= 80 ? 'error' : connectionUsagePercent >= 60 ? 'warning' : ''}" style="width: ${connectionUsagePercent}%"></div>
                </div>
                <span style="display: block; margin-top: 4px; font-size: 12px;">${connectionUsagePercent}%</span>
                ` : '-'}
            </td>
            <td>${stats.total_processed || 0}</td>
            <td>${stats.batches_executed || 0}</td>
            ${renderDeadlockColumns(name)}
        </tr>
        `;
    }).join('');
    
    checkAlertConditions();
}

function renderDeadlockColumns(dbName) {
    const d = _deadlockDbMap[dbName];
    const t = (k, fallback) => typeof i18n !== 'undefined' ? i18n.t(k) : fallback;
    if (!d) {
        return '<td>-</td><td>-</td><td>-</td><td>-</td><td>-</td>';
    }
    const stateIcons = {
        'closed': '🟢',
        'open': '🔴',
        'half_open': '🟡',
        'unknown': '⚪',
    };
    const alertStyles = { 'normal': '', 'warning': 'background-color: #fff3cd;', 'critical': 'background-color: #f8d7da;' };
    return `
            <td>${stateIcons[d.state] || d.state || '-'}</td>
            <td class="${d.deadlock_count > 0 ? 'error' : ''}">${d.deadlock_count || 0}</td>
            <td>${d.half_open_success || 0}</td>
            <td>${d.half_open_failure || 0}</td>
            <td style="${alertStyles[d.alert_level] || ''}">${(d.alert_level || '-').toUpperCase()}</td>`;
}

// API 请求页面
async function fetchAPIRequests() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过 API 请求数据获取');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/http/requests/recent?hours=24&limit=200&offset=0&include_internal=${showAPIIntternalRequests}`);
        const result = await response.json();
        updateAPIRequestsDisplay({ recent_requests: result.requests || [] });
    } catch (error) {
        console.error('获取 API 请求失败:', error);
    }
}

function updateAPIRequestsDisplay(data) {
    const tbodyEl = document.getElementById('api-requests-tbody');
    let requests = data.recent_requests || [];
    
    // 计算24小时前的时间戳
    const twentyFourHoursAgo = Date.now() / 1000 - (24 * 60 * 60);
    
    // 根据开关状态决定是否过滤内部请求，同时过滤最近24小时的请求
    const filteredRequests = showAPIIntternalRequests ? 
        requests.filter(request => request.timestamp >= twentyFourHoursAgo) :
        requests.filter(request => {
            // 过滤掉客户端IP为127.0.0.1、localhost或::1的请求，同时检查时间
            return request.client_ip !== '127.0.0.1' && request.client_ip !== 'localhost' && request.client_ip !== '::1' && request.timestamp >= twentyFourHoursAgo;
        });
    
    // 根据时间戳倒序排序
    filteredRequests.sort((a, b) => b.timestamp - a.timestamp);
    
    // 如果需要标记为已读，则将所有400+请求标记为已读
    if (shouldMarkAPIRequestsAsRead) {
        const readStatus = getAPIRequestReadStatus();
        filteredRequests.forEach(req => {
            if (req.status_code >= 400) {
                const requestId = generateAPIRequestId(req.timestamp, req.method, req.path, req.status_code);
                readStatus.add(requestId);
            }
        });
        saveAPIRequestReadStatus(readStatus);
        shouldMarkAPIRequestsAsRead = false;
    }
    
    // 获取已读状态
    const readStatus = getAPIRequestReadStatus();
    
    // 检查是否有未读的400+请求
    const hasUnreadErrors = filteredRequests.some(req => {
        if (req.status_code >= 400) {
            const requestId = generateAPIRequestId(req.timestamp, req.method, req.path, req.status_code);
            return !readStatus.has(requestId);
        }
        return false;
    });
    
    // 更新接收请求页签的红点角标
    const apiRequestsBadge = document.getElementById('api-requests-badge');
    if (apiRequestsBadge) {
        apiRequestsBadge.style.display = hasUnreadErrors ? 'inline-block' : 'none';
    }
    
    if (filteredRequests.length === 0) {
        tbodyEl.innerHTML = '<tr><td colspan="9" class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_api_requests') : '暂无 API 请求记录') + '</td></tr>';
        return;
    }
    
    // 使用文档片段进行批量DOM操作
    const fragment = document.createDocumentFragment();
    
    filteredRequests.forEach((req, index) => {
        const timeStr = formatDateTime(req.timestamp, 'datetime');
        
        const methodClass = req.method.toLowerCase();
        const statusClass = req.status_code >= 400 ? 'error' : (req.status_code >= 300 ? 'warning' : 'success');
        const errorMsg = req.error_message || '';
        
        // 转义特殊字符，防止HTML属性值被截断
        const escapedPath = req.path.replace(/"/g, '&quot;');
        const escapedErrorMsg = errorMsg.replace(/"/g, '&quot;');
        
        // 根据响应时间设置样式
        const durationMs = req.duration * 1000;
        let durationClass = '';
        if (durationMs > 1000) {
            durationClass = 'duration-slow';
        } else if (durationMs > 500) {
            durationClass = 'duration-medium';
        }
        
        // 处理查询参数显示
        let queryParamsDisplay = '';
        if (req.query_params) {
            try {
                const parsedParams = JSON.parse(req.query_params);
                if (Object.keys(parsedParams).length > 0) {
                    queryParamsDisplay = Object.entries(parsedParams)
                        .map(([key, value]) => `${key}=${decodeURIComponent(value)}`)
                        .join('&');
                }
            } catch (e) {
                try {
                    queryParamsDisplay = decodeURIComponent(req.query_params);
                } catch (e2) {
                    queryParamsDisplay = req.query_params;
                }
            }
        }
        
        const statusDescription = getStatusDescription(req.status_code);
        const statusText = statusDescription ? `${req.status_code} ${statusDescription}` : `${req.status_code}`;
        
        const tr = document.createElement('tr');
        tr.onclick = () => showRequestDetail(index);
        tr.dataset.requestIndex = index;
        tr.innerHTML = `
            <td class="font-mono">${index + 1}</td>
            <td>${timeStr}</td>
            <td><span class="api-method ${methodClass}">${req.method}</span></td>
            <td class="font-mono" style="font-size: 12px;">${req.path}</td>
            <td class="font-mono" style="font-size: 12px; max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${queryParamsDisplay}">${queryParamsDisplay || '-'}</td>
            <td><span class="api-status ${statusClass}">${statusText}</span></td>
            <td class="${durationClass}">${durationMs.toFixed(0)}ms</td>
            <td>${req.client_ip}</td>
            <td class="error-message-cell" title="${escapedErrorMsg}">${errorMsg}</td>
        `;
        fragment.appendChild(tr);
    });
    
    // 清空并添加新内容
    tbodyEl.innerHTML = '';
    tbodyEl.appendChild(fragment);
    
    // 存储过滤和排序后的请求数据，以便点击时使用，限制最近100条
    const filteredAndSortedRequests = filteredRequests.slice(0, 100);
    window.apiRequestsData = {
        ...data,
        recent_requests: filteredAndSortedRequests
    };
}

// 显示请求详情（大字段懒加载：基础信息从内存渲染，request_body/response_body 异步拉取）
async function showRequestDetail(index) {
    const data = window.apiRequestsData;
    if (!data || !data.recent_requests || !data.recent_requests[index]) {
        console.error('请求数据不存在');
        return;
    }
    
    const req = data.recent_requests[index];
    const modalEl = document.getElementById('api-request-modal');
    const requestInfoEl = document.getElementById('api-detail-request-info');
    const requestBodyEl = document.getElementById('api-detail-request-body');
    const responseBodyEl = document.getElementById('api-detail-response-body');
    
    // 格式化时间
    const date = new Date(req.timestamp * 1000);
    const timeStr = `${date.getFullYear()}-${(date.getMonth()+1).toString().padStart(2,'0')}-${date.getDate().toString().padStart(2,'0')} ${date.getHours().toString().padStart(2,'0')}:${date.getMinutes().toString().padStart(2,'0')}:${date.getSeconds().toString().padStart(2,'0')}`;
    
    // 处理查询参数显示
    let queryParamsDisplay = '';
    if (req.query_params) {
        try {
            const parsedParams = JSON.parse(req.query_params);
            if (Object.keys(parsedParams).length > 0) {
                queryParamsDisplay = Object.entries(parsedParams)
                    .map(([key, value]) => `${key}=${value}`)
                    .join('&');
            }
        } catch (e) {
            queryParamsDisplay = req.query_params;
        }
    }
    

    
    const statusDescription = getStatusDescription(req.status_code);
    const statusText = statusDescription ? `${req.status_code} ${statusDescription}` : `${req.status_code}`;
    
    // 更新请求信息
    requestInfoEl.innerHTML = `
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.timestamp') : '时间戳'}</span>
            <span class="api-detail-info-value">${timeStr}</span>
        </div>
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.method') : '方法'}</span>
            <span class="api-detail-info-value">${req.method}</span>
        </div>
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.path') : '路径'}</span>
            <span class="api-detail-info-value">${req.path}</span>
        </div>
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.query_params') : '查询参数'}</span>
            <span class="api-detail-info-value font-mono" style="font-size: 12px; max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${queryParamsDisplay}">${queryParamsDisplay || '-'}</span>
        </div>
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.status') : '状态码'}</span>
            <span class="api-detail-info-value">${statusText}</span>
        </div>
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.duration') : '响应时间'}</span>
            <span class="api-detail-info-value">${(req.duration * 1000).toFixed(0)}ms</span>
        </div>
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.client_ip') : '客户端IP'}</span>
            <span class="api-detail-info-value">${req.client_ip}</span>
        </div>
        ${req.error_message ? `
        <div class="api-detail-info-item">
            <span class="api-detail-info-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.col.error_message') : '错误信息'}</span>
            <span class="api-detail-info-value" style="color: var(--error-color)">${req.error_message}</span>
        </div>
        ` : ''}
    `;
    
    // 大字段懒加载：先放 loading 占位，再调详情接口填充
    const loadingTxt = typeof i18n !== 'undefined' ? (i18n.t('monitor.status.loading') || '加载中...') : '加载中...';
    requestBodyEl.textContent = loadingTxt;
    responseBodyEl.textContent = loadingTxt;
    requestBodyEl.dataset.requestIndex = String(index);
    responseBodyEl.dataset.requestIndex = String(index);
    
    let requestBodyContent = { display: '', length: 0 };
    let responseBodyContent = { display: '', length: 0 };
    
    try {
        const resp = await fetch(`${API_BASE}/http/requests/${req.id}`);
        if (resp.ok) {
            const detail = await resp.json();
            requestBodyContent = formatBodyForDisplay(detail.request_body);
            responseBodyContent = formatBodyForDisplay(detail.response_body);
        } else {
            const errTxt = typeof i18n !== 'undefined' ? (i18n.t('monitor.status.load_failed') || '加载失败') : '加载失败';
            requestBodyContent = { display: errTxt, length: 0 };
            responseBodyContent = { display: errTxt, length: 0 };
        }
    } catch (e) {
        const errTxt = typeof i18n !== 'undefined' ? (i18n.t('monitor.status.load_failed') || '加载失败') : '加载失败';
        requestBodyContent = { display: errTxt, length: 0 };
        responseBodyContent = { display: errTxt, length: 0 };
    }

    // 竞态防护：modal 是单例复用，快速切换行时慢响应后到会覆盖新行的 loading/内容；
    // 仅当两个元素仍同步归属当前请求时才写入
    if (requestBodyEl.dataset.requestIndex !== String(index) ||
        responseBodyEl.dataset.requestIndex !== String(index)) return;
    requestBodyEl.textContent = requestBodyContent.display;
    responseBodyEl.textContent = responseBodyContent.display;
    
    // 更新数据量警告
    updateBodySizeWarning('request', requestBodyContent.length);
    updateBodySizeWarning('response', responseBodyContent.length);
    
    // 重置高亮按钮状态
    document.querySelectorAll('.section-actions button').forEach(btn => {
        const highlightOn = typeof i18n !== 'undefined' ? i18n.t('monitor.highlight.on') : '已高亮';
        const highlightOff = typeof i18n !== 'undefined' ? i18n.t('monitor.highlight.off') : '高亮';
        if (btn.textContent === highlightOn) {
            btn.textContent = highlightOff;
        }
    });
    

    
    // 显示模态对话框
    modalEl.style.display = 'flex';
    
    // 阻止背景滚动
    document.body.style.overflow = 'hidden';
}

// 隐藏请求详情
function hideRequestDetail() {
    const modalEl = document.getElementById('api-request-modal');
    modalEl.style.display = 'none';
    
    // 恢复背景滚动
    document.body.style.overflow = '';
    
    // 清理请求体和响应体内容，避免内存泄漏
    const requestBodyEl = document.getElementById('api-detail-request-body');
    const responseBodyEl = document.getElementById('api-detail-response-body');
    if (requestBodyEl) {
        requestBodyEl.textContent = '';
    }
    if (responseBodyEl) {
        responseBodyEl.textContent = '';
    }
    
    // 重置高亮按钮状态
    document.querySelectorAll('.section-actions button').forEach(btn => {
        const highlightOn = typeof i18n !== 'undefined' ? i18n.t('monitor.highlight.on') : '已高亮';
        const highlightOff = typeof i18n !== 'undefined' ? i18n.t('monitor.highlight.off') : '高亮';
        if (btn.textContent === highlightOn) {
            btn.textContent = highlightOff;
        }
    });
}

// 高亮请求体
function highlightRequestBody() {
    const requestBodyEl = document.getElementById('api-detail-request-body');
    if (typeof Prism !== 'undefined' && requestBodyEl) {
        // 保存原始内容
        const originalContent = requestBodyEl.textContent;
        // 清理旧的高亮内容
        requestBodyEl.innerHTML = originalContent;
        // 重新高亮
        Prism.highlightElement(requestBodyEl);
        // 更新按钮状态
        const btn = document.querySelector('.section-actions button:nth-child(1)');
        if (btn) {
            btn.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.highlight.on') : '已高亮';
        }
    }
}

// 高亮响应体
function highlightResponseBody() {
    const responseBodyEl = document.getElementById('api-detail-response-body');
    if (typeof Prism !== 'undefined' && responseBodyEl) {
        // 保存原始内容
        const originalContent = responseBodyEl.textContent;
        // 清理旧的高亮内容
        responseBodyEl.innerHTML = originalContent;
        // 重新高亮
        Prism.highlightElement(responseBodyEl);
        // 更新按钮状态
        const btn = document.querySelectorAll('.section-actions')[1].querySelector('button:nth-child(1)');
        if (btn) {
            btn.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.highlight.on') : '已高亮';
        }
    }
}

// 复制请求体到剪贴板
// 通用复制到剪贴板函数（支持降级方案）
function copyToClipboard(text) {
    // 优先使用现代 Clipboard API
    if (navigator.clipboard && navigator.clipboard.writeText) {
        return navigator.clipboard.writeText(text);
    }
    
    // 降级方案：使用 textarea + execCommand
    return new Promise((resolve, reject) => {
        const textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.style.position = 'fixed';
        textarea.style.left = '-9999px';
        textarea.style.opacity = '0';
        document.body.appendChild(textarea);
        
        // 选择文本
        textarea.select();
        textarea.setSelectionRange(0, textarea.value.length);  // 兼容移动设备
        
        try {
            const successful = document.execCommand('copy');
            if (successful) {
                resolve();
            } else {
                reject(new Error(typeof i18n !== 'undefined' ? i18n.t('monitor.copy.error') : '复制失败'));
            }
        } catch (err) {
            reject(err);
        } finally {
            document.body.removeChild(textarea);
        }
    });
}

// 复制请求体到剪贴板
function copyRequestBody() {
    const requestBodyEl = document.getElementById('api-detail-request-body');
    if (!requestBodyEl) return;
    
    // 从原始数据源获取request_id
    const requestIndex = parseInt(requestBodyEl.dataset.requestIndex);
    let requestId = null;
    
    if (!isNaN(requestIndex) && window.apiRequestsData && window.apiRequestsData.recent_requests && window.apiRequestsData.recent_requests[requestIndex]) {
        requestId = window.apiRequestsData.recent_requests[requestIndex].request_id;
    }
    
    // 如果有request_id，尝试从数据库获取完整数据
    if (requestId) {
        fetch(`${API_BASE}/history/http/by-request-id/${requestId}`)
            .then(response => {
                if (!response.ok) throw new Error('获取完整数据失败');
                return response.json();
            })
            .then(data => {
                if (data.request_body) {
                    const content = formatBody(data.request_body);
                    copyToClipboard(content)
                        .then(() => showCopySuccess(requestBodyEl))
                        .catch(err => {
                            console.error('复制失败:', err);
                            alert(typeof i18n !== 'undefined' ? i18n.t('monitor.copy.failed') : '复制失败，请手动复制');
                        });
                } else {
                    throw new Error('请求体为空');
                }
            })
            .catch(err => {
                console.warn('从数据库获取完整数据失败，使用内存数据:', err);
                // 降级：使用内存中的数据
                copyFromMemory();
            });
    } else {
        // 没有request_id，直接使用内存数据
        copyFromMemory();
    }
    
    function copyFromMemory() {
        let content = '';
        
        if (!isNaN(requestIndex) && window.apiRequestsData && window.apiRequestsData.recent_requests && window.apiRequestsData.recent_requests[requestIndex]) {
            content = formatBody(window.apiRequestsData.recent_requests[requestIndex].request_body);
        }
        
        if (!content || content.trim() === '') {
            content = requestBodyEl.textContent;
        }
        
        if (!content || content.trim() === '') {
            content = requestBodyEl.innerText;
        }
        
        copyToClipboard(content)
            .then(() => showCopySuccess(requestBodyEl))
            .catch(err => {
                console.error('复制失败:', err);
                alert(typeof i18n !== 'undefined' ? i18n.t('monitor.copy.failed') : '复制失败，请手动复制');
            });
    }
}

function showCopySuccess(element) {
    const sectionActions = element.closest('.api-detail-section').querySelector('.section-actions');
    const btn = sectionActions ? sectionActions.querySelector('button:nth-child(2)') : null;
    if (btn) {
        const originalText = btn.textContent;
        btn.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.copy.success') : '已复制';
        setTimeout(() => {
            btn.textContent = originalText;
        }, 2000);
    }
}

// 复制响应体到剪贴板
function copyResponseBody() {
    const responseBodyEl = document.getElementById('api-detail-response-body');
    if (!responseBodyEl) return;
    
    // 从原始数据源获取request_id
    const requestIndex = parseInt(responseBodyEl.dataset.requestIndex);
    let requestId = null;
    
    if (!isNaN(requestIndex) && window.apiRequestsData && window.apiRequestsData.recent_requests && window.apiRequestsData.recent_requests[requestIndex]) {
        requestId = window.apiRequestsData.recent_requests[requestIndex].request_id;
    }
    
    // 如果有request_id，尝试从数据库获取完整数据
    if (requestId) {
        fetch(`${API_BASE}/history/http/by-request-id/${requestId}`)
            .then(response => {
                if (!response.ok) throw new Error('获取完整数据失败');
                return response.json();
            })
            .then(data => {
                if (data.response_body) {
                    const content = formatBody(data.response_body);
                    copyToClipboard(content)
                        .then(() => showCopySuccess(responseBodyEl))
                        .catch(err => {
                            console.error('复制失败:', err);
                            alert(typeof i18n !== 'undefined' ? i18n.t('monitor.copy.failed') : '复制失败，请手动复制');
                        });
                } else {
                    throw new Error('响应体为空');
                }
            })
            .catch(err => {
                console.warn('从数据库获取完整数据失败，使用内存数据:', err);
                // 降级：使用内存中的数据
                copyFromMemory();
            });
    } else {
        // 没有request_id，直接使用内存数据
        copyFromMemory();
    }
    
    function copyFromMemory() {
        let content = '';
        
        if (!isNaN(requestIndex) && window.apiRequestsData && window.apiRequestsData.recent_requests && window.apiRequestsData.recent_requests[requestIndex]) {
            content = formatBody(window.apiRequestsData.recent_requests[requestIndex].response_body);
        }
        
        if (!content || content.trim() === '') {
            content = responseBodyEl.textContent;
        }
        
        if (!content || content.trim() === '') {
            content = responseBodyEl.innerText;
        }
        
        copyToClipboard(content)
            .then(() => showCopySuccess(responseBodyEl))
            .catch(err => {
                console.error('复制失败:', err);
                alert(typeof i18n !== 'undefined' ? i18n.t('monitor.copy.failed') : '复制失败，请手动复制');
            });
    }
}

function refreshAPIRequests() {
    fetchAPIRequests();
}

async function resetAPIStats() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过 API 统计重置');
        return;
    }
    
    try {
        await fetch(`${API_BASE}/http/reset`, { method: 'POST' });
        fetchAPIRequests();
    } catch (error) {
        console.error('重置 API 统计失败:', error);
    }
}

// 按日期获取请求记录
async function fetchRequestsByDate() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过按日期获取请求记录');
        return;
    }
    
    const datePicker = document.getElementById('api-date-picker');
    const date = datePicker.value;
    
    if (!date) {
        alert(typeof i18n !== 'undefined' ? i18n.t('monitor.prompt.select_date') : '请选择日期');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/http/requests?date=${date}`);
        const data = await response.json();
        updateAPIRequestsTable(data.requests);
        
        // 更新页面标题，显示当前查询的日期
        const pageTitle = document.querySelector('#page-api-requests h2');
        if (pageTitle) {
            const titleText = typeof i18n !== 'undefined' ? i18n.t('monitor.page.http_requests_log') : '接收请求记录';
            pageTitle.textContent = `${titleText} (${date})`;
        }
    } catch (error) {
        console.error('按日期获取请求记录失败:', error);
        alert(typeof i18n !== 'undefined' ? i18n.t('monitor.prompt.fetch_failed') : '获取请求记录失败，请稍后重试');
    }
}

function updateAPIRequestsTable(requests) {
    const tableBody = document.getElementById('api-requests-tbody');
    if (!tableBody) return;
    
    // 限制存储最近100条数据
    const limitedRequests = requests.slice(0, 100);
    
    if (limitedRequests.length === 0) {
        const emptyText = typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_api_requests') : '暂无 API 请求记录';
        tableBody.innerHTML = '<tr><td colspan="9" class="empty-state">' + emptyText + '</td></tr>';
        return;
    }
    
    // 使用文档片段减少DOM操作次数
    const fragment = document.createDocumentFragment();
    
    limitedRequests.forEach((req, index) => {
        const timeStr = formatDateTime(req.timestamp, 'datetime');
        
        const methodClass = req.method.toLowerCase();
        const statusClass = req.status_code >= 400 ? 'error' : (req.status_code >= 300 ? 'warning' : 'success');
        const errorMsg = req.error_message || '';
        
        // 转义特殊字符，防止HTML属性值被截断
        const escapedPath = req.path.replace(/"/g, '&quot;');
        const escapedErrorMsg = errorMsg.replace(/"/g, '&quot;');
        
        // 根据响应时间设置样式
        const durationMs = req.response_time;
        let durationClass = '';
        if (durationMs > 1000) {
            durationClass = 'duration-slow';
        } else if (durationMs > 500) {
            durationClass = 'duration-medium';
        }
        
        // 处理查询参数显示
        let queryParamsDisplay = '';
        if (req.query_params) {
            try {
                const parsedParams = JSON.parse(req.query_params);
                if (Object.keys(parsedParams).length > 0) {
                    queryParamsDisplay = Object.entries(parsedParams)
                        .map(([key, value]) => `${key}=${decodeURIComponent(value)}`)
                        .join('&');
                }
            } catch (e) {
                try {
                    queryParamsDisplay = decodeURIComponent(req.query_params);
                } catch (e2) {
                    queryParamsDisplay = req.query_params;
                }
            }
        }
        
        const statusDescription = getStatusDescription(req.status_code);
        const statusText = statusDescription ? `${req.status_code} ${statusDescription}` : `${req.status_code}`;
        
        const tr = document.createElement('tr');
        tr.onclick = () => {
            // 存储当前请求数据，以便点击时使用
            window.apiRequestsData = {
                recent_requests: limitedRequests
            };
            showRequestDetail(index);
        };
        tr.dataset.requestIndex = index;
        tr.innerHTML = `
            <td class="font-mono">${index + 1}</td>
            <td>${timeStr}</td>
            <td><span class="api-method ${methodClass}">${req.method}</span></td>
            <td class="font-mono" style="font-size: 12px;">${req.path}</td>
            <td class="font-mono" style="font-size: 12px; max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${queryParamsDisplay}">${queryParamsDisplay || '-'}</td>
            <td><span class="api-status ${statusClass}">${statusText}</span></td>
            <td class="${durationClass}">${durationMs.toFixed(0)}ms</td>
            <td>${req.client_ip}</td>
            <td class="error-message-cell" title="${escapedErrorMsg}">${errorMsg}</td>
        `;
        fragment.appendChild(tr);
    });
    
    tableBody.innerHTML = '';
    tableBody.appendChild(fragment);
}

// 按日期获取对外请求记录
async function fetchOutboundRequestsByDate() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过按日期获取对外请求记录');
        return;
    }
    
    const datePicker = document.getElementById('outbound-date-picker');
    const date = datePicker.value;
    
    if (!date) {
        alert(typeof i18n !== 'undefined' ? i18n.t('monitor.prompt.select_date') : '请选择日期');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/outbound-http/requests?date=${date}`);
        const data = await response.json();
        updateOutboundRequestsTable(data.requests);
        
        // 更新页面标题，显示当前查询的日期
        const pageTitle = document.querySelector('#page-outbound-requests h2');
        if (pageTitle) {
            const titleText = typeof i18n !== 'undefined' ? i18n.t('monitor.page.outbound_requests_log') : '发送请求记录';
            pageTitle.textContent = `${titleText} (${date})`;
        }
    } catch (error) {
        console.error('按日期获取对外请求记录失败:', error);
        alert(typeof i18n !== 'undefined' ? i18n.t('monitor.prompt.fetch_outbound_failed') : '获取对外请求记录失败，请稍后重试');
    }
}

// 日志页面
async function fetchLogsPage() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过日志数据获取');
        return;
    }
    
    try {
        const level = document.getElementById('log-page-level').value;
        const url = `${API_BASE}/logs?limit=100${level ? `&level=${level}` : ''}`;
        const response = await fetch(url);
        const data = await response.json();
        // 确保data.logs存在
        updateLogsPageDisplay(data.logs || []);
    } catch (error) {
        console.error('获取日志失败:', error);
        // 发生错误时显示空日志
        updateLogsPageDisplay([]);
    }
}

function updateLogsPageDisplay(logs) {
    const tbodyEl = document.getElementById('logs-tbody');
    
    if (logs.length === 0) {
        tbodyEl.innerHTML = '<tr><td colspan="5" class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_logs') : '暂无日志记录') + '</td></tr>';
        checkAlertConditions();
        return;
    }
    
    // 从 localStorage 获取已读状态
    const readStatus = getReadStatusFromStorage();
    
    // 过滤掉非 warning 和 error 级别的日志
    const warningErrorLogs = logs.filter(log => log.level === 'warning' || log.level === 'error');
    
    // 根据开关状态过滤日志
    const filteredLogs = showReadLogs ? warningErrorLogs : warningErrorLogs.filter(log => {
        const logId = generateLogId(log.timestamp, log.module, log.message);
        return !readStatus.has(logId);
    });
    
    if (filteredLogs.length === 0) {
        tbodyEl.innerHTML = '<tr><td colspan="5" class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_logs') : '暂无日志记录') + '</td></tr>';
        checkAlertConditions();
        return;
    }
    
    tbodyEl.innerHTML = filteredLogs.map((log, index) => {
        const timeStr = formatDateTime(log.timestamp, 'datetime');
        
        // 确保 title 属性使用完整的消息内容
        const fullMessage = log.message || '';
        
        // 生成唯一日志 ID
        const logId = generateLogId(log.timestamp, log.module, log.message);
        
        // 检查是否已读
        const isRead = readStatus.has(logId);
        const readStatusClass = isRead ? 'read' : 'unread';
        const readIcon = isRead ? '✓' : '';
        
        // 转义消息中的特殊字符，防止HTML属性值被截断
        const escapedFullMessage = fullMessage
            .replace(/&/g, '&amp;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
        
        // 移除模块名称中的"smart_"前缀
        const moduleName = log.module.replace(/^smart_/, '');
        
        return `
            <tr data-log-id="${logId}" data-log-index="${index}" class="${readStatusClass}" onclick="showLogDetail(${index})">
                <td class="font-mono">${index + 1}</td>
                <td>${timeStr}</td>
                <td><span class="log-level-badge ${log.level}">${log.level.toUpperCase()}</span></td>
                <td>${moduleName}</td>
                <td class="log-message-cell" title="${escapedFullMessage}" data-full-message="${escapedFullMessage}">${escapeHtml(log.message || '')}</td>
                <td class="read-status-cell">
                    <span class="read-checkbox ${readStatusClass}" onclick="toggleLogReadStatus('${logId}'); event.stopPropagation();">${readIcon}</span>
                </td>
            </tr>
        `;
    }).join('');
    
    // 保存日志数据，以便点击时使用
    window.logsData = filteredLogs;
    
    checkAlertConditions();
    checkUnreadLogs();
    
    // 悬停效果由全局事件委托处理
}

// 生成日志唯一 ID
function generateLogId(timestamp, module, message) {
    const str = `${timestamp}:${module}:${message}`;
    let hash = 0;
    for (let i = 0; i < str.length; i++) {
        const char = str.charCodeAt(i);
        hash = ((hash << 5) - hash) + char;
        hash = hash & hash;
    }
    return Math.abs(hash).toString(16);
}

// 从 localStorage 获取已读状态
function getReadStatusFromStorage() {
    try {
        const stored = localStorage.getItem('monitor_log_read_status');
        return stored ? new Set(JSON.parse(stored)) : new Set();
    } catch (e) {
        console.error('读取已读状态失败:', e);
        return new Set();
    }
}

// 保存已读状态到 localStorage
function saveReadStatusToStorage(readStatus) {
    try {
        localStorage.setItem('monitor_log_read_status', JSON.stringify(Array.from(readStatus)));
    } catch (e) {
        console.error('保存已读状态失败:', e);
    }
}

// 生成接收请求唯一 ID
function generateAPIRequestId(timestamp, method, path, statusCode) {
    const str = `${timestamp}:${method}:${path}:${statusCode}`;
    let hash = 0;
    for (let i = 0; i < str.length; i++) {
        const char = str.charCodeAt(i);
        hash = ((hash << 5) - hash) + char;
        hash = hash & hash;
    }
    return Math.abs(hash).toString(16);
}

// 生成发送请求唯一 ID
function generateOutboundRequestId(timestamp, method, url, statusCode) {
    const str = `${timestamp}:${method}:${url}:${statusCode}`;
    let hash = 0;
    for (let i = 0; i < str.length; i++) {
        const char = str.charCodeAt(i);
        hash = ((hash << 5) - hash) + char;
        hash = hash & hash;
    }
    return Math.abs(hash).toString(16);
}

// 从 localStorage 获取接收请求已读状态
function getAPIRequestReadStatus() {
    try {
        const stored = localStorage.getItem('monitor_api_request_read_status');
        return stored ? new Set(JSON.parse(stored)) : new Set();
    } catch (e) {
        console.error('读取接收请求已读状态失败:', e);
        return new Set();
    }
}

// 保存接收请求已读状态到 localStorage
function saveAPIRequestReadStatus(readStatus) {
    try {
        localStorage.setItem('monitor_api_request_read_status', JSON.stringify(Array.from(readStatus)));
    } catch (e) {
        console.error('保存接收请求已读状态失败:', e);
    }
}

// 从 localStorage 获取发送请求已读状态
function getOutboundRequestReadStatus() {
    try {
        const stored = localStorage.getItem('monitor_outbound_request_read_status');
        return stored ? new Set(JSON.parse(stored)) : new Set();
    } catch (e) {
        console.error('读取发送请求已读状态失败:', e);
        return new Set();
    }
}

// 保存发送请求已读状态到 localStorage
function saveOutboundRequestReadStatus(readStatus) {
    try {
        localStorage.setItem('monitor_outbound_request_read_status', JSON.stringify(Array.from(readStatus)));
    } catch (e) {
        console.error('保存发送请求已读状态失败:', e);
    }
}

// 切换日志已读状态
function toggleLogReadStatus(logId) {
    const readStatus = getReadStatusFromStorage();
    
    if (readStatus.has(logId)) {
        readStatus.delete(logId);
    } else {
        readStatus.add(logId);
    }
    
    saveReadStatusToStorage(readStatus);
    
    // 更新显示
    const row = document.querySelector(`tr[data-log-id="${logId}"]`);
    if (row) {
        const checkbox = row.querySelector('.read-checkbox');
        const isRead = readStatus.has(logId);
        
        if (isRead) {
            row.classList.remove('unread');
            row.classList.add('read');
            checkbox.classList.remove('unread');
            checkbox.classList.add('read');
            checkbox.textContent = '✓';
        } else {
            row.classList.remove('read');
            row.classList.add('unread');
            checkbox.classList.remove('read');
            checkbox.classList.add('unread');
            checkbox.textContent = '';
        }
    }
    
    checkAlertConditions();
    checkUnreadLogs();
}

// 初始化悬停效果
function initHoverEffect() {
    // 创建全局悬停元素
    const tooltip = document.createElement('div');
    tooltip.className = 'custom-tooltip';
    tooltip.style.position = 'absolute';
    tooltip.style.backgroundColor = '#f0f0f0'; // 烟灰底色
    tooltip.style.color = '#333';
    tooltip.style.padding = '10px 15px';
    tooltip.style.borderRadius = '8px'; // 圆角矩形框
    tooltip.style.boxShadow = '0 4px 12px rgba(0,0,0,0.15)';
    tooltip.style.zIndex = '1000';
    tooltip.style.maxWidth = '500px';
    tooltip.style.wordBreak = 'break-word';
    tooltip.style.whiteSpace = 'pre-wrap'; // 保留空白字符和换行
    tooltip.style.display = 'none';
    document.body.appendChild(tooltip);
    
    // 保存事件处理函数的引用
    const mouseEnterHandler = (e) => {
        if (e.target && typeof e.target.closest === 'function') {
            const cell = e.target.closest('.log-message-cell');
            if (cell) {
                // 获取完整的消息内容
                const fullMessage = cell.getAttribute('data-full-message');
                if (fullMessage !== null && fullMessage !== undefined) {
                    // 移除默认的 title 行为
                    cell.removeAttribute('title');
                    
                    // 显示悬停框
                    const rect = cell.getBoundingClientRect();
                    tooltip.style.left = `${rect.left}px`;
                    tooltip.style.top = `${rect.bottom + 10}px`;
                    tooltip.textContent = fullMessage || '';
                    tooltip.style.display = 'block';
                }
            }
        }
    };
    
    const mouseLeaveHandler = (e) => {
        if (e.target && typeof e.target.closest === 'function') {
            const cell = e.target.closest('.log-message-cell');
            if (cell) {
                tooltip.style.display = 'none';
            }
        }
    };
    
    const mouseMoveHandler = (e) => {
        if (e.target && typeof e.target.closest === 'function') {
            const cell = e.target.closest('.log-message-cell');
            if (!cell) {
                tooltip.style.display = 'none';
            }
        } else {
            // 如果 e.target 不支持 closest 方法，直接隐藏悬停框
            tooltip.style.display = 'none';
        }
    };
    
    // 添加事件监听器
    document.addEventListener('mouseenter', mouseEnterHandler);
    document.addEventListener('mouseleave', mouseLeaveHandler);
    document.addEventListener('mousemove', mouseMoveHandler);
    
    // 页面卸载时移除事件监听器
    window.addEventListener('beforeunload', function() {
        document.removeEventListener('mouseenter', mouseEnterHandler);
        document.removeEventListener('mouseleave', mouseLeaveHandler);
        document.removeEventListener('mousemove', mouseMoveHandler);
        // 移除悬停元素
        if (tooltip && tooltip.parentNode) {
            tooltip.parentNode.removeChild(tooltip);
        }
    });
}

// 批量标记已读
function markAllLogsAsRead() {
    const logRows = document.querySelectorAll('#logs-tbody tr[data-log-id]');
    const logIds = Array.from(logRows).map(row => row.getAttribute('data-log-id'));
    
    if (logIds.length === 0) {
        return;
    }
    
    const readStatus = getReadStatusFromStorage();
    logIds.forEach(id => readStatus.add(id));
    saveReadStatusToStorage(readStatus);
    
    // 刷新日志列表
    fetchLogsPage();
}

// 清空已读状态
function clearReadStatus() {
    try {
        localStorage.removeItem('monitor_log_read_status');
        
        // 刷新日志列表
        fetchLogsPage();
    } catch (e) {
        console.error('清空已读状态失败:', e);
    }
}

// 页面加载完成后初始化悬停效果
document.addEventListener('DOMContentLoaded', initHoverEffect);

function refreshLogsPage() {
    fetchLogsPage();
}

// 定时任务详情页面
async function fetchSchedulerPage() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过定时任务详情数据获取');
        return;
    }

    try {
        const response = await fetch(`${API_BASE}/scheduler`);
        const data = await response.json();
        updateSchedulerDetailDisplay(data);
    } catch (error) {
        console.error('获取定时任务详情失败:', error);
    }
}

// scheduler 页签独立快速轮询逻辑见文件上方 switchPage 定义之前

function updateSchedulerDetailDisplay(data) {
    console.log('定时任务数据:', data);
    // 乐观状态收敛式对账（替代原来的无条件 clear）：
    //  - server 下发 is_running=true：接管 running，保留/补写起点时间，保证计秒连续
    //  - server 下发 is_running=false 但乐观集合里有：仅当最新执行历史记录时间 >= 起点
    //    （证明本轮已执行完）才清除乐观标记与起点；否则是 server 5 秒缓存空窗，保留乐观防误判空闲
    const jobsRaw = data.jobs || [];
    const finishedIds = [];
    jobsRaw.forEach(job => {
        if (job.is_running) {
            _optimisticTriggeredJobIds.add(job.id);
            if (!_runningJobStartTimes[job.id]) _runningJobStartTimes[job.id] = Date.now();
        } else if (_optimisticTriggeredJobIds.has(job.id)) {
            const start = _runningJobStartTimes[job.id];
            const latest = (job.execution_history || [])[0];
            if (start && latest && latest.time && new Date(latest.time).getTime() >= start - 2000) {
                finishedIds.push(job.id);
            } else if (start && Date.now() - start > _OPTIMISTIC_MAX_AGE_MS) {
                // 终极兜底：乐观标记超时强制清除，防止未知场景（如后端 MISSED 记录缺失、
                // 任务列表异常等）导致乐观标记滞留、全局互斥永久锁死所有手动触发按钮
                console.warn('乐观触发标记超时强制清除:', job.id);
                finishedIds.push(job.id);
            }
        }
    });
    finishedIds.forEach(id => {
        _optimisticTriggeredJobIds.delete(id);
        delete _runningJobStartTimes[id];
    });
    const gridEl = document.getElementById('scheduler-detail-grid');
    const scheduler = data.scheduler || {};
    let jobs = jobsRaw;
    
    // 更新徽章
    const badge = document.getElementById('scheduler-detail-badge');
    if (scheduler.running) {
        badge.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.status.running') : '运行中';
        badge.className = 'badge healthy';
    } else {
        badge.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.status.stopped') : '已停止';
        badge.className = 'badge warning';
    }

    // 任务执行统计（错过/超时/异常）已移至 overview 的 scheduler-info 展示
    if (jobs.length === 0) {
        gridEl.innerHTML = '<div class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_scheduler') : '暂无定时任务') + '</div>';
        return;
    }
    
    // 项目级任务优先显示，系统级任务排在最后
    // 任务级别由后端 get_jobs_info 下发 is_project_job 字段（job_id 以 project_files. 前缀判定），
    // 不再依赖前端 environment 缓存，避免缓存过期/被清空时所有任务误判为系统级
    jobs.sort((a, b) => {
        const aIsProjectTask = !!a.is_project_job;
        const bIsProjectTask = !!b.is_project_job;
        if (aIsProjectTask && !bIsProjectTask) return -1;   // 项目级排前
        if (!aIsProjectTask && bIsProjectTask) return 1;    // 系统级排后
        return 0;
    });

    // 全局互斥：任一任务正在执行（后端 is_running 或乐观集合）→ 所有「立即执行」按钮统一 disable，
    // 直到该任务真实执行完（复用收敛式对账清理乐观集合），避免并发手动触发多个任务
    const anyRunning = jobs.some(j => !!j.is_running) || _optimisticTriggeredJobIds.size > 0;
    
    gridEl.innerHTML = jobs.map(job => {
        const maxExecutionTime = job.max_execution_time ? `${job.max_execution_time.toFixed(2)} ` + (typeof i18n !== 'undefined' ? i18n.t('monitor.other.seconds') : '秒') : (typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.default') : '默认');

        // 判断任务级别：以后端下发的 is_project_job 为准，不再用 job.name 匹配 projectDir
        const isProjectTask = !!job.is_project_job;
        const isSystemTask = !isProjectTask;

        // 手动触发按钮三态：
        //  - allow_manual_trigger=false → 不渲染按钮
        //  - allow_manual_trigger=true 但 manual_trigger_enabled=false（未配置 ADMIN_PASSWORD）→ disable + title 提示
        //  - 任务正在执行（next_run_time <= now，已到点排队/执行中）→ disable + title 提示
        //  - 正常 → 可点击
        const canManual = job.allow_manual_trigger !== false;
        const manualEnabled = data.manual_trigger_enabled === true;
        let triggerBtnHtml = '';
        if (canManual) {
            const btnLabel = typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_now') : '立即执行';
            // 判定任务是否正在执行：优先用后端下发的 job.is_running（真实执行窗口 SUBMITTED~EXECUTED/ERROR），
            // 兜底：本会话刚成功触发过（乐观禁用），不等 server 刷新直接 disable，防重复触发
            let isRunning = !!job.is_running || _optimisticTriggeredJobIds.has(job.id);
            let nextSoon = false;
            if (!isRunning && job.next_run_time) {
                const next = new Date(job.next_run_time);
                if (!isNaN(next.getTime())) {
                    const nextTs = next.getTime();
                    if (nextTs - Date.now() < 3 * 60 * 1000) nextSoon = true;  // 距下次定时触发不足 3 分钟
                }
            }
            if (!manualEnabled) {
                const disabledTip = typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_disabled_no_pwd') : '未配置运维密码，手动触发已禁用';
                triggerBtnHtml = `<button class="scheduler-trigger-btn disabled" disabled title="${disabledTip}">▶ ${btnLabel}</button>`;
            } else if (isRunning) {
                const runningTip = typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_running_tip') : '任务正在执行';
                triggerBtnHtml = `<button class="scheduler-trigger-btn disabled" disabled title="${runningTip}">▶ ${btnLabel}</button>`;
            } else if (anyRunning) {
                // 全局互斥：有其他任务正在执行，当前任务虽空闲但也禁用，避免并发手动触发多个任务
                const lockedTip = typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_locked_other') : '有其他任务正在执行，暂不可手动触发';
                triggerBtnHtml = `<button class="scheduler-trigger-btn disabled" disabled title="${lockedTip}">▶ ${btnLabel}</button>`;
            } else if (nextSoon) {
                const soonTip = typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_next_soon') : '下一次定时触发临近，为避免系统拥堵，暂时禁止手动触发';
                triggerBtnHtml = `<button class="scheduler-trigger-btn disabled" disabled title="${soonTip}">▶ ${btnLabel}</button>`;
            } else {
                triggerBtnHtml = `<button class="scheduler-trigger-btn" data-job-id="${job.id}" title="${btnLabel}">▶ ${btnLabel}</button>`;
            }
        }
        
        // 解析下次执行时间为日期和时间部分
        let timeStr = typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.not_scheduled') : '未计划';
        let dateStr = '';
        if (job.next_run_time) {
            let date;
            if (typeof job.next_run_time === 'number') {
                date = new Date(job.next_run_time * 1000);
            } else if (typeof job.next_run_time === 'string') {
                date = new Date(job.next_run_time);
            } else {
                date = new Date(job.next_run_time);
            }
            
            if (!isNaN(date.getTime())) {
                timeStr = `${date.getHours().toString().padStart(2, '0')}:${date.getMinutes().toString().padStart(2, '0')}`;
                
                // 计算日期差值，显示相对时间
                const today = new Date();
                today.setHours(0, 0, 0, 0);
                
                const jobDate = new Date(date);
                jobDate.setHours(0, 0, 0, 0);
                
                const diffTime = jobDate - today;
                const diffDays = Math.floor(diffTime / (1000 * 60 * 60 * 24));
                
                if (diffDays === 0) {
                    dateStr = typeof i18n !== 'undefined' ? i18n.t('monitor.date.today') : '今天';
                } else if (diffDays === 1) {
                    dateStr = typeof i18n !== 'undefined' ? i18n.t('monitor.time.tomorrow') : '明天';
                } else if (diffDays === 2) {
                    dateStr = typeof i18n !== 'undefined' ? i18n.t('monitor.time.day_after_tomorrow') : '后天';
                } else {
                    dateStr = `${date.getFullYear()}-${(date.getMonth() + 1).toString().padStart(2, '0')}-${date.getDate().toString().padStart(2, '0')}`;
                }
            }
        }
        
        return `
        <div class="scheduler-detail-item ${isSystemTask ? 'system-task' : ''}" data-job-id="${job.id}">
            <div class="scheduler-time-dot"></div>
            <div class="scheduler-time-section">
                <span class="scheduler-date">${dateStr}</span>
                <span class="scheduler-time">${timeStr}</span>
                ${(job.is_running || _optimisticTriggeredJobIds.has(job.id))
                    ? `<span class="scheduler-countdown running">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.running') : '执行中'}</span>`
                    : (job.next_run_time ? `<span class="scheduler-countdown" data-next-run-time="${job.next_run_time}">${formatNextExecutionTime(job.next_run_time)}</span>` : '')}
                ${triggerBtnHtml}
            </div>
            <div class="scheduler-content-section">
                <div class="scheduler-detail-header">
                    <a href="#" class="scheduler-detail-name">${job.description || job.name || job.id}</a>
                    <span class="scheduler-detail-status">
                        <span class="status-dot healthy"></span>
                        ${(() => {
                            const taskType = isSystemTask ? 
                                (typeof i18n !== 'undefined' ? i18n.t('monitor.task.system') : '系统') : 
                                (typeof i18n !== 'undefined' ? i18n.t('monitor.task.project') : '项目');
                            return typeof i18n !== 'undefined' ? taskType : taskType + '级任务';
                        })()}
                    </span>
                </div>
                <table class="scheduler-detail-table">
                    <tr class="scheduler-detail-row">
                        <td class="scheduler-detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.rule') : '定时规则'}</td>
                        <td class="scheduler-detail-value">${job.trigger || (typeof i18n !== 'undefined' ? i18n.t('monitor.time.unknown') : '未知')}</td>
                    </tr>
                    <tr class="scheduler-detail-row">
                        <td class="scheduler-detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.last_run') : '最近执行'}</td>
                        <td class="scheduler-detail-value execution-history">
                            ${(job.is_running || _optimisticTriggeredJobIds.has(job.id))
                                ? (() => {
                                    if (!_runningJobStartTimes[job.id]) _runningJobStartTimes[job.id] = Date.now();
                                    const elapsed = Math.floor((Date.now() - _runningJobStartTimes[job.id]) / 1000);
                                    return `<span class="execution-status running" data-running-job-id="${job.id}">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.running') : '执行中'} ${elapsed}s</span>`;
                                })()
                                : (_runningJobStartTimes[job.id] && (delete _runningJobStartTimes[job.id], '')) || ''}
                            ${job.execution_history && job.execution_history.length > 0 ?
                                job.execution_history.slice().sort((a, b) => new Date(b.time) - new Date(a.time)).map(record => `
                                    <span class="execution-status ${record.error ? 'error' : 'success'}" ${record.error ? `title="${record.error}"` : ''}>
                                        ${formatRecentExecutionTime(record.time)}
                                    </span>
                                `).join('') :
                                // 正在执行时隐藏「从未执行」（语义矛盾：执行中就不是从未执行）
                                ((job.is_running || _optimisticTriggeredJobIds.has(job.id)) ? '' :
                                    `<span class="execution-status never-executed">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.never_run') : '从未执行'}</span>`)
                            }
                        </td>
                    </tr>

                    <tr class="scheduler-detail-row">
                        <td class="scheduler-detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.max_time') : '最大执行时间'}</td>
                        <td class="scheduler-detail-value">${maxExecutionTime}</td>
                    </tr>
                    ${job.execution_time ? `
                    <tr class="scheduler-detail-row">
                        <td class="scheduler-detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.task.avg_time') : '平均执行时间'}</td>
                        <td class="scheduler-detail-value">${(job.execution_time * 1000).toFixed(0)} ms</td>
                    </tr>
                    ` : ''}

                </table>
            </div>
        </div>
        `;
    }).join('');

    // 触发按钮事件委托（点击 → 弹密码模态框 → 鉴权 → 调触发接口）
    gridEl.querySelectorAll('.scheduler-trigger-btn:not(.disabled)').forEach(btn => {
        btn.addEventListener('click', () => onTriggerSchedulerJob(btn.dataset.jobId));
    });

    // 自动脉冲：每个 job 最新一条执行记录若为失败（error），加红色脉冲 3 秒
    // 覆盖定时到点失败、手动触发失败两种场景，不依赖 pulseLatestExecutionRecord
    gridEl.querySelectorAll('.scheduler-detail-item').forEach(card => {
        // 只取「最新一条」执行记录（列表按时间倒序，第一个即最新），再判断其是否失败
        const latestStatus = card.querySelector('.execution-history .execution-status');
        if (latestStatus && latestStatus.classList.contains('error')) {
            latestStatus.classList.add('execution-pulse-error');
            setTimeout(() => latestStatus.classList.remove('execution-pulse-error'), 3000);
        }
    });
}

// ===== 定时任务手动触发 =====
let _triggerOverlayTimer = null;
// 乐观禁用集合：触发成功（202）后立即把 jobId 标记为「已触发中」，
// 不等 server 下次 /scheduler 刷新，堵住遮罩关闭→按钮刷新之间的窗口期，防止重复触发。
// 每次 fetchSchedulerPage() 刷新后清空（server 真相优先）。
const _optimisticTriggeredJobIds = new Set();
// running 状态首次出现时间字典 {jobId: timestamp}，DOM 重建时计秒不重置
const _runningJobStartTimes = {};
// 乐观标记最大保留时长（10 分钟）：history 收敛失败时（如后端 MISSED 记录缺失）超时强制清除，
// 防止全局互斥永久锁死所有手动触发按钮
const _OPTIMISTIC_MAX_AGE_MS = 10 * 60 * 1000;

async function onTriggerSchedulerJob(jobId) {
    // 已登录 db-admin 体系（peg_main.t_user 账号），直接复用当前 token 触发
    // 前端二次校验：重新拉取 /scheduler 定位目标任务的 next_run_time，
    // 若距下一次执行 < 3 分钟则拒绝（与按钮 disable 口径一致，防止按钮被 enable 的窗口期内误触发）
    try {
        const chkResp = await fetch(`${API_BASE}/scheduler`);
        const chkData = await chkResp.json();
        const chkJob = (chkData.jobs || []).find(j => j.id === jobId);
        if (chkJob && chkJob.next_run_time) {
            const nextTs = new Date(chkJob.next_run_time).getTime();
            if (!isNaN(nextTs) && nextTs - Date.now() < 3 * 60 * 1000) {
                const tip = typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_next_soon') : '下一次定时触发临近，为避免系统拥堵，暂时禁止手动触发';
                alert(tip);
                return;
            }
        }
    } catch (e) {
        if (e.code === 'unauthorized') {
            DbAdminAuth.showLogin();
            return;
        }
        // 校验拉取失败不阻断主流程，交给后端守卫
        console.warn('触发前 next_run_time 二次校验失败，忽略:', e);
    }

    // 展示遮罩并计时（方案A：接口立即返回，遮罩仅作「已加入队列」提示 + 防连点）
    showTriggerOverlay();
    try {
        const resp = await DbAdminAuth.fetch(`${API_BASE}/scheduler/jobs/${encodeURIComponent(jobId)}/trigger`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({})
        });
        const data = await resp.json();
        if (resp.status === 202 && data.success) {
            // 触发成功：立即乐观禁用该 job 的按钮，堵住遮罩关闭→server 刷新之间的重复触发窗口
            _optimisticTriggeredJobIds.add(jobId);
            // 3 秒倒计时结束后关闭遮罩，并刷新一次 /scheduler 让「最近执行」列出现新记录（脉冲）
            setTimeout(async () => {
                hideTriggerOverlay();
                await fetchSchedulerPage();
                pulseLatestExecutionRecord(jobId);
            }, 3000);
        } else {
            hideTriggerOverlay();
            // 401：token 已被服务端判无效，清掉本地 token 弹登录遮罩
            if (resp.status === 401) {
                DbAdminAuth.clearToken();
                DbAdminAuth.showLogin();
            }
            const errText = data.error === 'job_already_queued'
                ? (typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_already_queued') : '任务已在执行队列中')
                : data.error === 'manual_trigger_not_allowed'
                    ? (typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_not_allowed') : '该任务不允许手动触发')
                : (typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_failed') : '触发失败');
            alert(errText);
        }
    } catch (e) {
        hideTriggerOverlay();
        alert(typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_failed') : '触发失败');
    }
}

// 弹出「确认 + 密码输入」整合模态框，resolve(密码) / 用户取消 resolve(null)
// 样式与 om.html 登录弹窗（.auth-overlay/.auth-box）对齐
function promptOmPassword() {
    return new Promise(resolve => {
        let modal = document.getElementById('trigger-auth-modal');
        if (!modal) {
            modal = document.createElement('div');
            modal.id = 'trigger-auth-modal';
            modal.className = 'auth-overlay';
            modal.style.display = 'none';
            modal.innerHTML = `
                <div class="auth-box">
                    <div class="auth-title">🔐 ${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_auth_title') : '手动触发定时任务'}</div>
                    <div class="auth-subtitle">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_auth_tip') : '此操作将立即执行该任务，请输入运维密码确认。'}</div>
                    <input type="password" class="auth-input" id="trigger-auth-password" placeholder="${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_auth_placeholder') : '运维密码'}" />
                    <button class="auth-btn" id="trigger-auth-confirm">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_confirm') : '确认执行'}</button>
                    <button class="auth-btn auth-btn-cancel" id="trigger-auth-cancel">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_cancel') : '取消'}</button>
                    <div class="auth-error" id="trigger-auth-error"></div>
                </div>
            `;
            document.body.appendChild(modal);
        }
        modal.style.display = 'flex';
        const pwdInput = modal.querySelector('#trigger-auth-password');
        pwdInput.value = '';
        modal.querySelector('#trigger-auth-error').textContent = '';
        setTimeout(() => pwdInput.focus(), 50);

        const cleanup = (val) => {
            modal.style.display = 'none';
            modal.querySelector('#trigger-auth-confirm').onclick = null;
            modal.querySelector('#trigger-auth-cancel').onclick = null;
            pwdInput.onkeydown = null;
            document.removeEventListener('keydown', escHandler);
            resolve(val);
        };
        const escHandler = (e) => { if (e.key === 'Escape') cleanup(null); };
        modal.querySelector('#trigger-auth-confirm').onclick = () => cleanup(pwdInput.value);
        modal.querySelector('#trigger-auth-cancel').onclick = () => cleanup(null);
        pwdInput.onkeydown = (e) => { if (e.key === 'Enter') cleanup(pwdInput.value); };
        document.addEventListener('keydown', escHandler);
        modal.onclick = (e) => { if (e.target === modal) cleanup(null); };
    });
}

// 执行中遮罩（方案A：仅作提示 + 防连点，5 秒后由调用方关闭）
function showTriggerOverlay() {
    let overlay = document.getElementById('trigger-running-overlay');
    if (!overlay) {
        overlay = document.createElement('div');
        overlay.id = 'trigger-running-overlay';
        overlay.className = 'auth-overlay';
        overlay.style.display = 'none';
        overlay.innerHTML = `
            <div class="auth-box trigger-running-content">
                <div class="trigger-running-spinner"></div>
                <div class="auth-title trigger-running-text">${typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.trigger_running') : '已加入执行队列'}</div>
                <div class="trigger-running-timer" id="trigger-running-timer">3s</div>
            </div>
        `;
        document.body.appendChild(overlay);
    }
    overlay.style.display = 'flex';
    const timerEl = overlay.querySelector('#trigger-running-timer');
    let secs = 3;  // 3 秒倒计时
    timerEl.textContent = secs + 's';
    if (_triggerOverlayTimer) clearInterval(_triggerOverlayTimer);
    _triggerOverlayTimer = setInterval(() => {
        secs -= 1;
        timerEl.textContent = secs + 's';
        if (secs <= 0) { clearInterval(_triggerOverlayTimer); _triggerOverlayTimer = null; }
    }, 1000);
}

function hideTriggerOverlay() {
    const overlay = document.getElementById('trigger-running-overlay');
    if (overlay) overlay.style.display = 'none';
    if (_triggerOverlayTimer) { clearInterval(_triggerOverlayTimer); _triggerOverlayTimer = null; }
}

// 触发成功后，对「最近执行」列的最新一条记录做 3 秒脉冲闪烁
function pulseLatestExecutionRecord(jobId) {
    // 通过卡片 data-job-id 直接定位（不再依赖按钮：按钮 disabled 时无 data-job-id，会定位失败）
    const gridEl = document.getElementById('scheduler-detail-grid');
    if (!gridEl) return;
    const card = gridEl.querySelector(`.scheduler-detail-item[data-job-id="${jobId}"]`);
    if (!card) return;
    const firstStatus = card.querySelector('.execution-history .execution-status');
    if (firstStatus) {
        firstStatus.classList.add('execution-pulse');
        setTimeout(() => firstStatus.classList.remove('execution-pulse'), 3000);
    }
}

function refreshSchedulerPage() {
    fetchSchedulerPage();
}

// 格式化最近执行时间（相对时间）
function formatRecentExecutionTime(timestamp) {
    if (!timestamp) return typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.never_run') : '从未执行';
    
    let date;
    if (typeof timestamp === 'number') {
        date = new Date(timestamp * 1000);
    } else if (typeof timestamp === 'string') {
        date = new Date(timestamp);
    } else {
        date = new Date(timestamp);
    }
    
    if (isNaN(date.getTime())) {
        return typeof i18n !== 'undefined' ? i18n.t('monitor.scheduler.never_run') : '从未执行';
    }
    
    // 检查是否在最近24小时内
    const now = new Date();
    const twentyFourHoursAgo = new Date(now.getTime() - 24 * 60 * 60 * 1000);
    
    if (date < twentyFourHoursAgo) {
        return typeof i18n !== 'undefined' ? i18n.t('monitor.time.over_24h') : '超过24小时';
    }
    
    // 计算日期差值
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    
    const execDate = new Date(date);
    execDate.setHours(0, 0, 0, 0);
    
    const diffTime = today - execDate;
    const diffDays = Math.floor(diffTime / (1000 * 60 * 60 * 24));
    
    let dayStr = '';
    if (diffDays === 0) {
        dayStr = typeof i18n !== 'undefined' ? i18n.t('monitor.date.today') : '今天';
    } else if (diffDays === 1) {
        dayStr = typeof i18n !== 'undefined' ? i18n.t('monitor.date.yesterday') : '昨天';
    } else {
        if (typeof i18n !== 'undefined') {
            dayStr = i18n.t('monitor.time.month_day').replace('{month}', execDate.getMonth() + 1).replace('{day}', execDate.getDate());
        } else {
            dayStr = `${execDate.getMonth() + 1}月${execDate.getDate()}日`;
        }
    }
    
    const timeStr = `${date.getHours().toString().padStart(2, '0')}:${date.getMinutes().toString().padStart(2, '0')}`;
    
    return `${dayStr} ${timeStr}`;
}

// 格式化下次执行时间（对于24小时内的任务显示倒计时）
function formatNextExecutionTime(timestamp) {
    if (!timestamp) return typeof i18n !== 'undefined' ? i18n.t('monitor.time.unknown') : '未知';
    
    let date;
    if (typeof timestamp === 'number') {
        date = new Date(timestamp * 1000);
    } else if (typeof timestamp === 'string') {
        date = new Date(timestamp);
    } else {
        date = new Date(timestamp);
    }
    
    if (isNaN(date.getTime())) {
        return typeof i18n !== 'undefined' ? i18n.t('monitor.time.unknown') : '未知';
    }
    
    const now = new Date();
    const diffMs = date - now;
    
    if (diffMs < 0) {
        return typeof i18n !== 'undefined' ? i18n.t('monitor.time.expired') : '已过期';
    }
    
    const diffHours = Math.floor(diffMs / (1000 * 60 * 60));
    
    if (diffHours < 24) {
        // 24小时内，显示实际倒计时
        const diffMinutes = Math.floor((diffMs % (1000 * 60 * 60)) / (1000 * 60));
        const diffSeconds = Math.floor((diffMs % (1000 * 60)) / 1000);
        
        return `${diffHours.toString().padStart(2, '0')}:${diffMinutes.toString().padStart(2, '0')}:${diffSeconds.toString().padStart(2, '0')}`;
    } else {
        // 超过24小时，显示"X天X小时后"
        const diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));
        const remainingHours = diffHours % 24;
        
        if (typeof i18n !== 'undefined') {
            return i18n.t('monitor.time.days_hours_later').replace('{days}', diffDays).replace('{hours}', remainingHours);
        } else {
            return `${diffDays}天${remainingHours}小时后`;
        }
    }
}

// 更新倒计时
function updateCountdowns() {
    // 更新时间轴旁边的倒计时（执行中的 span 不设 data-next-run-time，故不进此分支）
    document.querySelectorAll('.scheduler-countdown').forEach(element => {
        const nextRunTimeStr = element.getAttribute('data-next-run-time');
        if (!nextRunTimeStr) return;
        const nextRunTime = new Date(nextRunTimeStr);
        const now = new Date();
        const diffMs = nextRunTime - now;
        if (diffMs < 0) return;  // 已到点但尚未被 server 刷新：等下次渲染，不置「执行中」（由后端 is_running 统一接管）

        const diffHours = Math.floor(diffMs / (1000 * 60 * 60));

        if (diffHours < 24) {
            // 24小时内，显示倒计时
            const diffMinutes = Math.floor((diffMs % (1000 * 60 * 60)) / (1000 * 60));
            const diffSeconds = Math.floor((diffMs % (1000 * 60)) / 1000);
            element.textContent = `${diffHours.toString().padStart(2, '0')}:${diffMinutes.toString().padStart(2, '0')}:${diffSeconds.toString().padStart(2, '0')}`;
        } else {
            // 超过24小时，显示"X天X小时后"
            const diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));
            const remainingHours = diffHours % 24;
            if (typeof i18n !== 'undefined') {
                element.textContent = i18n.t('monitor.time.days_hours_later').replace('{days}', diffDays).replace('{hours}', remainingHours);
            } else {
                element.textContent = `${diffDays}天${remainingHours}小时后`;
            }
        }
    });

    // 更新「执行中 Ns」徽章的秒数：起点时间由渲染时写入 _runningJobStartTimes，每秒递增
    document.querySelectorAll('.execution-status.running[data-running-job-id]').forEach(el => {
        const jobId = el.dataset.runningJobId;
        const start = _runningJobStartTimes[jobId];
        if (!start) return;
        const elapsed = Math.floor((Date.now() - start) / 1000);
        // 保留 i18n 前缀（执行中/running 等），仅替换秒数
        const baseText = el.textContent.replace(/\s*\d+s$/, '');
        el.textContent = `${baseText} ${elapsed}s`;
    });
}

// 启动倒计时更新
setInterval(updateCountdowns, 1000);

// 开关状态：是否显示内部请求
let showInternalRequests = false;
// 开关状态：是否显示接收请求中的内部请求
let showAPIIntternalRequests = false;
// 开关状态：是否显示已读日志，默认隐藏已读
let showReadLogs = false;
// 存储发送请求数据
let outboundRequestsData = [];

// 获取发送请求数据
async function fetchOutboundRequests() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过发送请求数据获取');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/outbound-http/requests/recent?hours=24&limit=200&offset=0&include_internal=${showInternalRequests}`);
        const result = await response.json();
        // DB 分页返回 { requests: [...] }；内部请求过滤与 24h 时间窗均由后端处理，此处仅按时间倒序（最新在前）
        const filteredRequests = (result.requests || []).sort((a, b) => b.timestamp - a.timestamp);
        
        updateOutboundRequestsTable(filteredRequests);
        
        // 如果需要标记为已读，则将所有400+请求标记为已读
        if (shouldMarkOutboundRequestsAsRead) {
            const readStatus = getOutboundRequestReadStatus();
            filteredRequests.forEach(req => {
                if (req.status_code >= 400) {
                    const requestId = generateOutboundRequestId(req.timestamp, req.method, req.url, req.status_code);
                    readStatus.add(requestId);
                }
            });
            saveOutboundRequestReadStatus(readStatus);
            shouldMarkOutboundRequestsAsRead = false;
        }
        
        // 获取已读状态
        const readStatus = getOutboundRequestReadStatus();
        
        // 检查是否有未读的400+请求
        const hasUnreadErrors = filteredRequests.some(req => {
            if (req.status_code >= 400) {
                const requestId = generateOutboundRequestId(req.timestamp, req.method, req.url, req.status_code);
                return !readStatus.has(requestId);
            }
            return false;
        });
        
        // 更新发送请求页签的红点角标
        const outboundRequestsBadge = document.getElementById('outbound-requests-badge');
        if (outboundRequestsBadge) {
            outboundRequestsBadge.style.display = hasUnreadErrors ? 'inline-block' : 'none';
        }
    } catch (error) {
        console.error('获取发送请求数据失败:', error);
    }
}

// 切换内部请求显示状态
function toggleInternalRequests() {
    const checkbox = document.getElementById('show-internal-requests');
    showInternalRequests = checkbox.checked;
    fetchOutboundRequests();
}

// 切换接收请求中的内部请求显示状态
function toggleAPIIntternalRequests() {
    const checkbox = document.getElementById('show-api-internal-requests');
    showAPIIntternalRequests = checkbox.checked;
    fetchAPIRequests();
}

// 切换已读日志显示状态
function toggleReadLogs() {
    const checkbox = document.getElementById('show-read-logs');
    showReadLogs = checkbox.checked;
    fetchLogsPage();
}



// 更新发送请求表格
function updateOutboundRequestsTable(requests) {
    const tableBody = document.getElementById('outbound-requests-table');
    if (!tableBody) return;
    
    // 限制存储最近100条数据
    outboundRequestsData = requests.slice(0, 100);
    
    // 调试：打印outboundRequestsData
    console.log('outboundRequestsData:', outboundRequestsData);
    
    if (outboundRequestsData.length === 0) {
        tableBody.innerHTML = '<tr><td colspan="6" class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_outbound_requests') : '暂无发送请求记录') + '</td></tr>';
        return;
    }
    
    // 使用文档片段减少DOM操作次数
    const fragment = document.createDocumentFragment();
    
    outboundRequestsData.forEach((request, index) => {
        const row = document.createElement('tr');
        row.innerHTML = formatOutboundRequestRow(request, index);
        row.onclick = () => showOutboundRequestDetail(index);
        row.setAttribute('data-request-index', index);
        fragment.appendChild(row);
    });
    
    tableBody.innerHTML = '';
    tableBody.appendChild(fragment);
}

// 获取状态码描述
function getStatusDescription(statusCode) {
    const statusDescriptions = {
        200: 'OK',
        201: 'Created',
        202: 'Accepted',
        204: 'No Content',
        400: 'Bad Request',
        401: 'Unauthorized',
        403: 'Forbidden',
        404: 'Not Found',
        405: 'Method Not Allowed',
        500: 'Internal Server Error',
        501: 'Not Implemented',
        502: 'Bad Gateway',
        503: 'Service Unavailable'
    };
    return statusDescriptions[statusCode] || '';
}

// 格式化发送请求行
function formatOutboundRequestRow(request, index) {
    const timestamp = formatDateTime(request.timestamp, 'datetime');
    const duration = (request.duration * 1000).toFixed(0);
    const statusClass = request.status_code >= 400 ? 'error' : (request.status_code >= 300 ? 'warning' : 'success');
    const durationClass = request.duration > 1 ? 'slow' : '';
    
    // 获取状态码描述
    const statusDescription = getStatusDescription(request.status_code);
    const statusText = statusDescription ? `${request.status_code} ${statusDescription}` : `${request.status_code}`;
    
    return `
    <tr data-request-index="${index}">
        <td class="font-mono">${index + 1}</td>
        <td>${timestamp}</td>
        <td><span class="method ${request.method.toLowerCase()}">${request.method}</span></td>
        <td class="url">${request.url}</td>
        <td class="status ${statusClass}">${statusText}</td>
        <td class="duration ${durationClass}">${duration}ms</td>
        <td>${request.module || 'unknown'}</td>
        <td class="error-message">${request.error_message || '-'}</td>
    </tr>
    `;
}

// 显示发送请求详情 - 优化版本
// 常量定义
const MAX_CONTENT_LENGTH = 10000;
const WARNING_THRESHOLD = 5000;
// 单例模态框容器
let outboundRequestModal = null;
let logDetailModal = null;

async function showOutboundRequestDetail(index) {
    const request = outboundRequestsData[index];
    if (!request) {
        console.error('请求数据不存在');
        return;
    }

    // 清理之前的模态框（单例模式）
    if (outboundRequestModal) {
        try {
            document.body.removeChild(outboundRequestModal);
        } catch (e) {
            console.warn('移除旧模态框失败:', e);
        }
        outboundRequestModal = null;
    }

    // 创建新模态框
    outboundRequestModal = document.createElement('div');
    outboundRequestModal.className = 'modal';
    outboundRequestModal.id = 'outbound-request-detail-modal';
    
    // 基础信息立即构建（全在内存里）
    let htmlContent = `
        <div class="modal-overlay" onclick="hideOutboundRequestDetail()"></div>
        <div class="modal-content">
            <div class="modal-header" style="display: flex; justify-content: space-between; align-items: center; padding: 10px 15px;">
                <h3 style="margin: 0; font-size: 18px;">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.outbound_detail') : '发送请求详情'}</h3>
                <div class="modal-actions" style="display: flex; align-items: center;">
                    <button class="export-btn" onclick="exportOutboundRequestDetail(${index})" style="padding: 8px 16px; border: none; border-radius: 8px; background-color: #4CAF50; color: white; font-weight: bold; cursor: pointer; font-size: 14px; transition: all 0.3s ease;">${typeof i18n !== 'undefined' ? i18n.t('monitor.btn.export') : '导出'}</button>
                    <button class="close-btn" onclick="hideOutboundRequestDetail()" style="padding: 8px 16px; border: none; border-radius: 8px; background-color: #f44336; color: white; cursor: pointer; font-size: 14px; margin-left: 10px;">&times;</button>
                </div>
            </div>
            <div class="modal-body" style="max-height: 70vh; overflow-y: auto;" id="outbound-detail-body">
                <div class="detail-section">
                    <h4>${typeof i18n !== 'undefined' ? i18n.t('monitor.card.db_status') : '基本信息'}</h4>
                    <table class="detail-table">
                        <tbody>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.timestamp') : '时间戳:'}</td>
                                <td class="detail-value">${typeof request.timestamp === 'string' ? request.timestamp : new Date(request.timestamp * 1000).toLocaleString('zh-CN')}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.method') : '方法:'}</td>
                                <td class="detail-value">${request.method}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">URL:</td>
                                <td class="detail-value">${request.url}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.status_code') : '状态码:'}</td>
                                <td class="detail-value ${request.status_code >= 400 ? 'error' : (request.status_code >= 300 ? 'warning' : 'success')}">${request.status_code}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.response_time') : '响应时间:'}</td>
                                <td class="detail-value ${request.duration > 1 ? 'slow' : ''}">${(request.duration * 1000).toFixed(0)}ms</td>
                            </tr>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.module') : '模块:'}</td>
                                <td class="detail-value">${request.module || 'unknown'}</td>
                            </tr>`;
    
    // 错误信息部分
    if (request.error_message) {
        htmlContent += `
        <tr>
            <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.error_msg') : '错误信息:'}</td>
            <td class="detail-value error">${escapeHtml(request.error_message)}</td>
        </tr>`;
    }
    
    const loadingTxt = typeof i18n !== 'undefined' ? (i18n.t('monitor.status.loading') || '加载中...') : '加载中...';
    htmlContent += `
                        </tbody>
                    </table>
                </div>
                <div id="outbound-detail-bigfields" data-request-id="${request.id}">
                    <p style="color:#888;text-align:center;padding:12px;">${loadingTxt}</p>
                </div>
            </div>
        </div>`;
    
    outboundRequestModal.innerHTML = htmlContent;
    document.body.appendChild(outboundRequestModal);
    
    // 阻止背景滚动
    document.body.style.overflow = 'hidden';

    // 大字段懒加载：调详情接口拿 headers / request_body / response_body
    try {
        const resp = await fetch(`${API_BASE}/outbound-http/requests/${request.id}`);
        if (resp.ok) {
            const detail = await resp.json();
            await _renderOutboundDetailBigFields(detail, request.id);
        } else {
            await _renderOutboundDetailBigFields(null, request.id);
        }
    } catch (e) {
        await _renderOutboundDetailBigFields(null, request.id);
    }

    // 使用局部语法高亮代替全局高亮
    highlightCodeBlocks(outboundRequestModal);
}

// 出站详情大字段渲染（懒加载回调）
// expectedRequestId：发起 fetch 时的请求 id。modal 每次点击都整体重建（同名 id 的 placeholder 会被新 modal 复用），
// 快速切换行时旧 fetch 慢返回会写进新 modal——写入前必须校验归属，否则显示错行数据
async function _renderOutboundDetailBigFields(detail, expectedRequestId) {
    const placeholder = document.getElementById('outbound-detail-bigfields');
    if (!placeholder) return;
    if (expectedRequestId !== undefined &&
        (placeholder.dataset.requestId !== String(expectedRequestId) || !document.contains(placeholder))) {
        return;
    }
    
    const failTxt = typeof i18n !== 'undefined' ? (i18n.t('monitor.status.load_failed') || '加载失败') : '加载失败';
    
    if (!detail) {
        placeholder.innerHTML = `<p style="color:#c00;text-align:center;padding:12px;">${failTxt}</p>`;
        return;
    }
    
    let parsedRequestHeaders = detail.request_headers;
    if (typeof parsedRequestHeaders === 'string') {
        try { parsedRequestHeaders = JSON.parse(parsedRequestHeaders); } catch (e) {}
    }
    let parsedResponseHeaders = detail.response_headers;
    if (typeof parsedResponseHeaders === 'string') {
        try { parsedResponseHeaders = JSON.parse(parsedResponseHeaders); } catch (e) {}
    }
    
    let inner = '';
    if (parsedRequestHeaders) {
        const hs = JSON.stringify(parsedRequestHeaders, null, 2);
        inner += createSectionWithTruncation(typeof i18n !== 'undefined' ? i18n.t('monitor.section.request_headers') : '请求头', hs, hs.length);
    }
    if (detail.request_body) {
        const body = formatBody(detail.request_body);
        inner += createSectionWithTruncation(typeof i18n !== 'undefined' ? i18n.t('monitor.section.request_body') : '请求体', body, body.length);
    }
    if (parsedResponseHeaders) {
        const hs = JSON.stringify(parsedResponseHeaders, null, 2);
        inner += createSectionWithTruncation(typeof i18n !== 'undefined' ? i18n.t('monitor.section.response_headers') : '响应头', hs, hs.length);
    }
    let respBodyDisplay = typeof i18n !== 'undefined' ? i18n.t('monitor.section.no_response') : '无响应体数据';
    let respBodyLen = 0;
    if (detail.response_body !== undefined && detail.response_body !== null) {
        try {
            respBodyDisplay = formatBody(detail.response_body);
            respBodyLen = respBodyDisplay.length;
        } catch (e) {
            respBodyDisplay = (typeof i18n !== 'undefined' ? i18n.t('monitor.section.response_failed') : '响应体处理失败: ') + e.message;
        }
    }
    inner += createSectionWithTruncation(typeof i18n !== 'undefined' ? i18n.t('monitor.section.response_body') : '响应体', respBodyDisplay, respBodyLen);
    placeholder.innerHTML = inner;
}

// 安全解析JSON
function parseJsonSafely(str) {
    if (!str) return null;
    if (typeof str !== 'string') return str;
    try {
        return JSON.parse(str);
    } catch (e) {
        console.log('解析JSON失败', e);
        return str;
    }
}

// 格式化时间戳
function formatTimestamp(timestamp) {
    if (typeof timestamp === 'string') return timestamp;
    return new Date(timestamp * 1000).toLocaleString('zh-CN');
}

// 格式化请求体/响应体
function formatBody(body) {
    if (typeof body === 'string') {
        try {
            const parsed = JSON.parse(body);
            return JSON.stringify(parsed, null, 2);
        } catch (e) {
            return body;
        }
    }
    return JSON.stringify(body, null, 2);
}

// 创建带截断功能的内容区域
function createSectionWithTruncation(title, content, length) {
    const isLarge = length > WARNING_THRESHOLD;
    const isTruncated = length > MAX_CONTENT_LENGTH;
    const truncatedText = typeof i18n !== 'undefined' ? i18n.t('monitor.section.truncated') : '[内容已截断，完整内容请导出查看]';
    let displayContent;
    if (isTruncated) {
        const truncated = content.substring(0, MAX_CONTENT_LENGTH);
        const lastNewline = truncated.lastIndexOf('\n');
        const cleanTruncated = lastNewline > 0 ? truncated.substring(0, lastNewline) : truncated;
        displayContent = cleanTruncated + '...\n\n' + truncatedText;
    } else {
        displayContent = content;
    }
    const warningHtml = isLarge ? `<div style="color: #ff9800; margin-bottom: 8px; font-size: 12px; display: flex; align-items: center;">${typeof i18n !== 'undefined' ? i18n.t('monitor.section.large_data_warning').replace('{count}', length.toLocaleString()) : '⚠️ 数据量较大(' + length.toLocaleString() + '字符)，可能影响显示性能'}</div>` : '';
    
    return `
        <div class="detail-section" style="margin-top: 15px;">
            <h4 style="margin: 0;">${title}</h4>
            ${warningHtml}
            <pre style="max-height: 300px; overflow-y: auto; word-wrap: break-word; white-space: pre-wrap;"><code class="language-json">${escapeHtml(displayContent)}</code></pre>
            ${isTruncated ? `<div style="text-align: right; margin-top: 4px; font-size: 12px; color: #666;">${typeof i18n !== 'undefined' ? i18n.t('monitor.section.showing_chars').replace('{count}', MAX_CONTENT_LENGTH.toLocaleString()) : '仅显示前' + MAX_CONTENT_LENGTH.toLocaleString() + '字符'}</div>` : ''}
        </div>`;
}

// 局部语法高亮
function highlightCodeBlocks(container) {
    if (typeof Prism === 'undefined') return;
    
    const codeBlocks = container.querySelectorAll('code.language-json');
    codeBlocks.forEach(block => {
        try {
            Prism.highlightElement(block);
        } catch (e) {
            console.warn('语法高亮失败:', e);
        }
    });
}

// HTML转义
function escapeHtml(str) {
    if (!str) return '';
    return str.replace(/&/g, '&amp;')
              .replace(/</g, '&lt;')
              .replace(/>/g, '&gt;')
              .replace(/"/g, '&quot;')
              .replace(/'/g, '&#39;');
}

// 隐藏发送请求详情
function hideOutboundRequestDetail() {
    if (outboundRequestModal) {
        try {
            // 清理语法高亮产生的额外元素
            const codeBlocks = outboundRequestModal.querySelectorAll('code');
            codeBlocks.forEach(block => {
                block.innerHTML = block.textContent;
            });
            
            document.body.removeChild(outboundRequestModal);
            outboundRequestModal = null;
        } catch (e) {
            console.warn('移除模态框失败:', e);
            outboundRequestModal = null;
        }
    }
    
    // 恢复背景滚动
    document.body.style.overflow = '';
}

// 格式化请求体/响应体用于显示（带截断）
function formatBodyForDisplay(body) {
    if (!body) {
        return { display: typeof i18n !== 'undefined' ? i18n.t('monitor.section.no_data') : '无数据', length: 0 };
    }
    
    let formattedBody = body;
    if (typeof body === 'string') {
        try {
            const parsed = JSON.parse(body);
            formattedBody = JSON.stringify(parsed, null, 2);
        } catch (e) {
            // 不是JSON，保持原样
        }
    } else {
        formattedBody = JSON.stringify(body, null, 2);
    }
    
    const length = formattedBody.length;
    const isTruncated = length > MAX_CONTENT_LENGTH;
    const truncatedText = typeof i18n !== 'undefined' ? i18n.t('monitor.section.truncated') : '[内容已截断，完整内容请复制查看]';
    let displayContent;
    if (isTruncated) {
        const truncated = formattedBody.substring(0, MAX_CONTENT_LENGTH);
        const lastNewline = truncated.lastIndexOf('\n');
        const cleanTruncated = lastNewline > 0 ? truncated.substring(0, lastNewline) : truncated;
        displayContent = cleanTruncated + '...\n\n' + truncatedText;
    } else {
        displayContent = formattedBody;
    }
    
    return { display: displayContent, length: length, truncated: isTruncated };
}

// 更新数据量警告
function updateBodySizeWarning(type, length) {
    const warningEl = document.getElementById(`api-detail-${type}-body-warning`);
    if (!warningEl) return;
    
    if (length > WARNING_THRESHOLD) {
        warningEl.textContent = typeof i18n !== 'undefined' ? i18n.t('monitor.section.large_data_warning').replace('{count}', length.toLocaleString()) : '⚠️ 数据量较大(' + length.toLocaleString() + '字符)';
        warningEl.style.display = 'block';
    } else {
        warningEl.style.display = 'none';
    }
}

// 导出发送请求详情（懒加载：大字段从详情接口拉取）
async function exportOutboundRequestDetail(index) {
    const request = outboundRequestsData[index];
    if (!request) {
        console.error('请求数据不存在');
        return;
    }
    
    // 懒加载大字段
    let detail = request;
    try {
        const resp = await fetch(`${API_BASE}/outbound-http/requests/${request.id}`);
        if (resp.ok) {
            detail = await resp.json();
        }
    } catch (e) {
        console.warn('导出时详情拉取失败，使用列表基础字段:', e);
    }
    
    // 解析可能的JSON字符串字段
    let parsedRequestHeaders = detail.request_headers;
    if (typeof parsedRequestHeaders === 'string') {
        try {
            parsedRequestHeaders = JSON.parse(parsedRequestHeaders);
        } catch (e) {
            console.log('解析请求头JSON失败', e);
        }
    }
    
    let parsedResponseHeaders = detail.response_headers;
    if (typeof parsedResponseHeaders === 'string') {
        try {
            parsedResponseHeaders = JSON.parse(parsedResponseHeaders);
        } catch (e) {
            console.log('解析响应头JSON失败', e);
        }
    }
    
    // 格式化请求体
    let formattedRequestBody = '';
    if (detail.request_body) {
        formattedRequestBody = detail.request_body;
        if (typeof detail.request_body === 'string') {
            try {
                formattedRequestBody = JSON.stringify(JSON.parse(detail.request_body), null, 2);
            } catch (e) {
                formattedRequestBody = detail.request_body;
            }
        } else {
            formattedRequestBody = JSON.stringify(detail.request_body, null, 2);
        }
    }
    
    // 格式化响应体
    let formattedResponseBody = typeof i18n !== 'undefined' ? i18n.t('monitor.section.no_response') : '无响应体数据';
    if (detail.response_body !== undefined && detail.response_body !== null) {
        try {
            if (typeof detail.response_body === 'string') {
                try {
                    // 尝试解析JSON
                    const parsed = JSON.parse(detail.response_body);
                    formattedResponseBody = JSON.stringify(parsed, null, 2);
                } catch (e) {
                    formattedResponseBody = detail.response_body;
                }
            } else {
                formattedResponseBody = JSON.stringify(detail.response_body, null, 2);
            }
        } catch (e) {
            const failedPrefix = typeof i18n !== 'undefined' ? i18n.t('monitor.section.response_failed') : '响应体处理失败: ';
            formattedResponseBody = failedPrefix + e.message;
        }
    }
    
    // 处理时间戳
    let timestampDisplay = '';
    let filenameTimestamp = '';
    if (typeof request.timestamp === 'string') {
        timestampDisplay = request.timestamp;
        filenameTimestamp = request.timestamp.replace(/[: ]/g, '-');
    } else {
        timestampDisplay = new Date(request.timestamp * 1000).toLocaleString('zh-CN');
        filenameTimestamp = new Date(request.timestamp * 1000).toISOString().replace(/[: ]/g, '-');
    }
    
    // 构建导出HTML
    let html = `
    <!DOCTYPE html>
    <html lang="zh-CN">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>发送请求详情</title>
        <style>
            body {
                font-family: Arial, sans-serif;
                margin: 20px;
                background-color: #f5f5f5;
            }
            .modal-content {
                background-color: #fff;
                border-radius: 8px;
                box-shadow: 0 2px 10px rgba(0,0,0,0.1);
                padding: 20px;
                max-width: 800px;
                margin: 0 auto;
            }
            .modal-header {
                display: flex;
                justify-content: space-between;
                align-items: center;
                margin-bottom: 20px;
                border-bottom: 1px solid #eee;
                padding-bottom: 10px;
            }
            .modal-header h3 {
                margin: 0;
                color: #333;
            }
            .detail-section {
                margin-bottom: 20px;
            }
            .detail-section h4 {
                margin: 0 0 10px 0;
                color: #555;
                border-bottom: 1px solid #eee;
                padding-bottom: 5px;
            }
            .detail-table {
                width: 100%;
                border-collapse: collapse;
            }
            .detail-table td {
                padding: 8px;
                border-bottom: 1px solid #eee;
            }
            .detail-label {
                font-weight: bold;
                width: 100px;
                color: #555;
            }
            .detail-value {
                color: #333;
            }
            .detail-value.error {
                color: #f44336;
            }
            .detail-value.success {
                color: #4CAF50;
            }
            .detail-value.warning {
                color: #faad14;
            }
            .detail-value.slow {
                color: #ff9800;
            }
            pre {
                background-color: #f9f9f9;
                border: 1px solid #ddd;
                border-radius: 4px;
                padding: 10px;
                overflow-x: auto;
                margin: 0;
            }
            code {
                font-family: 'Courier New', Courier, monospace;
            }
        </style>
    </head>
    <body>
        <div class="modal-content">
            <div class="modal-header">
                <h3>发送请求详情</h3>
            </div>
            <div class="modal-body">
                <div class="detail-section">
                    <h4>${typeof i18n !== 'undefined' ? i18n.t('monitor.section.basic_info') : '基本信息'}</h4>
                    <table class="detail-table">
                        <tbody>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.timestamp') : '时间戳:'}</td>
                                <td class="detail-value">${timestampDisplay}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.method') : '方法:'}</td>
                                <td class="detail-value">${request.method}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">URL:</td>
                                <td class="detail-value">${request.url}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.status_code') : '状态码:'}</td>
                                <td class="detail-value ${request.status_code >= 400 ? 'error' : (request.status_code >= 300 ? 'warning' : 'success')}">${request.status_code}</td>
                            </tr>
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.response_time') : '响应时间:'}</td>
                                <td class="detail-value ${request.duration > 1 ? 'slow' : ''}">${(request.duration * 1000).toFixed(0)}ms</td>
                            </tr>`;
    
    if (request.error_message) {
        html += `
                            <tr>
                                <td class="detail-label">${typeof i18n !== 'undefined' ? i18n.t('monitor.modal.error_msg') : '错误信息:'}</td>
                                <td class="detail-value error">${request.error_message}</td>
                            </tr>`;
    }
    
    html += `
                        </tbody>
                    </table>
                </div>`;
    
    if (parsedRequestHeaders) {
        html += `
                <div class="detail-section">
                    <h4>请求头</h4>
                    <pre><code>${JSON.stringify(parsedRequestHeaders, null, 2)}</code></pre>
                </div>`;
    }
    
    if (formattedRequestBody) {
        html += `
                <div class="detail-section">
                    <h4>请求体</h4>
                    <pre><code>${formattedRequestBody}</code></pre>
                </div>`;
    }
    
    if (parsedResponseHeaders) {
        html += `
                <div class="detail-section">
                    <h4>响应头</h4>
                    <pre><code>${JSON.stringify(parsedResponseHeaders, null, 2)}</code></pre>
                </div>`;
    }
    
    if (formattedResponseBody) {
        html += `
                <div class="detail-section">
                    <h4>响应体</h4>
                    <pre><code>${formattedResponseBody}</code></pre>
                </div>`;
    }
    
    html += `
            </div>
        </div>
    </body>
    </html>
    `;
    
    // 导出为HTML文件
    const blob = new Blob([html], { type: 'text/html' });
    const urlBlob = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = urlBlob;
    
    // 获取时间戳作为文件名
    a.download = `outbound-request-${filenameTimestamp}.html`;
    
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(urlBlob);
}




// 刷新发送请求数据
function refreshOutboundRequests() {
    fetchOutboundRequests();
}

// 重置发送请求统计
async function resetOutboundStats() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过发送请求统计重置');
        return;
    }
    
    try {
        const response = await fetch(`${API_BASE}/outbound-http/reset`, { method: 'POST' });
        const data = await response.json();
        alert(data.message);
        fetchOutboundRequests();
    } catch (error) {
        console.error('重置发送请求统计失败:', error);
        alert(typeof i18n !== 'undefined' ? i18n.t('monitor.prompt.reset_failed') : '重置失败，请重试');
    }
}

// 添加请求时间戳，用于控制请求频率
const requestTimestamps = new Map();
const REQUEST_INTERVAL = 5000; // 请求间隔，单位毫秒

// 获取并更新overview页面的发送请求数据
async function fetchOverviewOutboundRequests() {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过overview页面发送请求数据获取');
        return;
    }
    
    // 检查请求频率，避免429错误
    const now = Date.now();
    const lastRequestTime = requestTimestamps.get('fetchOverviewOutboundRequests');
    if (lastRequestTime && now - lastRequestTime < REQUEST_INTERVAL) {
        console.log('请求频率过高，跳过overview页面发送请求数据获取');
        return;
    }
    
    try {
        // 记录请求时间
        requestTimestamps.set('fetchOverviewOutboundRequests', now);
        
        // 列表与流量统计并行获取，避免串行往返；流量统计失败不影响列表展示
        const metricsPromise = fetch(`${API_BASE}/outbound-http`).catch((metricsError) => {
            console.warn('获取发送请求流量统计失败:', metricsError);
            return null;
        });
        console.log('开始获取发送请求数据，API路径:', `${API_BASE}/outbound-http/all`);
        const [response, metricsResp] = await Promise.all([
            fetch(`${API_BASE}/outbound-http/all`),
            metricsPromise
        ]);
        console.log('获取发送请求数据响应状态:', response.status);
        
        if (!response.ok) {
            // 处理429错误
            if (response.status === 429) {
                console.warn('请求频率过高，服务器返回429错误');
                // 使用默认值
                const defaultSummary = {
                    total_requests: 0,
                    error_rate: 0,
                    avg_response_time: 0,
                    requests_per_minute: 0,
                    total_request_bytes: 0,
                    total_response_bytes: 0
                };
                updateOverviewOutboundSummary(defaultSummary);
                updateOverviewOutboundList([]);
                return;
            }
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        
        const requests = await response.json();
        console.log('获取发送请求数据成功，请求数量:', requests.length);
        
        // 计算24小时前的时间戳
        const twentyFourHoursAgo = Date.now() / 1000 - (24 * 60 * 60);
        
        // 过滤内部请求和最近24小时的请求
        const baseUrl = 'http://localhost:8000';
        const filteredRequests = requests.filter(request => {
            return !request.url.startsWith(baseUrl) && request.timestamp >= twentyFourHoursAgo;
        });
        console.log('过滤后请求数量:', filteredRequests.length);
        
        // 计算统计信息
        let summary = {
            total_requests: 0,
            error_rate: 0,
            avg_response_time: 0,
            requests_per_minute: 0
        };
        
        if (filteredRequests.length > 0) {
            const totalRequests = filteredRequests.length;
            const errorRequests = filteredRequests.filter(req => req.status_code >= 400).length;
            const totalResponseTime = filteredRequests.reduce((sum, req) => sum + req.duration, 0);
            
            summary = {
                total_requests: totalRequests,
                error_rate: (errorRequests / totalRequests) * 100,
                avg_response_time: totalResponseTime / totalRequests,
                requests_per_minute: 0
            };
        }
        
        // 出站流量字节：取后端 collector 的累计值（与入站 /http summary 的 total_*_bytes 口径一致）
        if (metricsResp && metricsResp.ok) {
            try {
                const metrics = await metricsResp.json();
                const metricsSummary = metrics.summary || {};
                summary.total_request_bytes = metricsSummary.total_request_bytes ?? 0;
                summary.total_response_bytes = metricsSummary.total_response_bytes ?? 0;
                // 真正 24 小时聚合（后端按 storage 聚合、排除内部请求），优先采用
                const m24 = metrics.summary_24h;
                if (m24) {
                    summary.total_requests = m24.total_requests;
                    summary.error_rate = m24.error_rate;
                    summary.avg_response_time = m24.avg_response_time;
                    // 与请求数/趋势图同源：出站 hourly 的 inbound_bytes=发出请求体，
                    // outbound_bytes=外呼响应体；无 hourly 时保留上方 collector 累计兜底。
                    if (Array.isArray(m24.hourly)) {
                        summary.total_request_bytes = _sumHourlyBytes(m24.hourly, 'inbound_bytes');
                        summary.total_response_bytes = _sumHourlyBytes(m24.hourly, 'outbound_bytes');
                    }
                    // 24h hourly trend：供 HTTP I/O 图表使用
                    _outboundHourlyCache = m24.hourly || null;
                    updateHttpIoTrendChart(_inboundHourlyCache, _outboundHourlyCache);
                }
            } catch (metricsError) {
                console.warn('解析发送请求流量统计失败:', metricsError);
            }
        }

        // 更新overview页面的统计
        updateOverviewOutboundSummary(summary);
        // 缓存出站实时 RPM，供收发请求 badge 小字合并渲染
        _httpIoOutboundRpm = (typeof summary.requests_per_minute === 'number')
            ? summary.requests_per_minute : 0;
        updateHttpIoBadgeRpm();
        
        // 更新overview页面的请求列表（显示最近5条）
        const recentRequests = filteredRequests.slice(0, 5);
        updateOverviewOutboundList(recentRequests);
        
        // 更新发送请求页签的红点角标（仅在异常状态发生变化时显示）
        const outboundRequestsBadge = document.getElementById('outbound-requests-badge');
        if (outboundRequestsBadge) {
            const hasErrors = summary.error_rate > 0;
            actualErrorState['outbound-requests'] = hasErrors;
            const confirmedHasError = badgeConfirmedHasError['outbound-requests'];
            const errorStateChanged = hasErrors !== confirmedHasError;
            outboundRequestsBadge.style.display = errorStateChanged ? 'inline-block' : 'none';
            // 更新已确认的错误状态，确保下次比较正确
            badgeConfirmedHasError['outbound-requests'] = hasErrors;
            // 保存已确认的错误状态到localStorage
            saveBadgeConfirmedHasError();
        }
    } catch (error) {
        console.error('获取overview页面发送请求数据失败:', error);
        console.error('错误详情:', error.message);
        console.error('错误堆栈:', error.stack);
        
        // 发生错误时使用默认值
        const defaultSummary = {
            total_requests: 0,
            error_rate: 0,
            avg_response_time: 0,
            requests_per_minute: 0,
            total_request_bytes: 0,
            total_response_bytes: 0
        };
        updateOverviewOutboundSummary(defaultSummary);
        updateOverviewOutboundList([]);
        
    }
}

// 更新overview页面的发送请求统计
function updateOverviewOutboundSummary(summary) {
    const totalEl = document.getElementById('outbound-total');
    const avgEl = document.getElementById('outbound-avg');
    const sentEl = document.getElementById('outbound-total-request');   // request_body 字节 → 应用发出去
    const recvEl = document.getElementById('outbound-total-response');  // response_body 字节 → 外部返回
    
    if (totalEl) {
        totalEl.textContent = summary.total_requests || 0;
    }
    if (avgEl) {
        avgEl.textContent = (summary.avg_response_time * 1000).toFixed(0) + 'ms';
    }
    if (sentEl && summary.total_request_bytes != null) {
        sentEl.textContent = formatBytes(summary.total_request_bytes);
    }
    if (recvEl && summary.total_response_bytes != null) {
        recvEl.textContent = formatBytes(summary.total_response_bytes);
    }
}

// ========= HTTP I/O 小时趋势图 =========

// 自定义 plugin：悬停档位的区域高亮（半透明竖条覆盖整个图表高度）
const hoverBandPlugin = {
    id: 'hoverBand',
    afterDraw(chart) {
        if (!chart._hoverBandIndex && chart._hoverBandIndex !== 0) return;
        const { ctx, chartArea, scales } = chart;
        const xScale = scales.x;
        const idx = chart._hoverBandIndex;

        // Chart.js 在 bar 模式下 xScale 每个标签中心即为该组 bar 中心
        const xCenter = xScale.getPixelForValue(idx);
        // 用相邻标签中心点差估算单档宽度（第 0 个和第 1 个标签中心距离）
        const n = chart.data.labels.length;
        let bandWidth;
        if (n >= 2) {
            bandWidth = Math.abs(xScale.getPixelForValue(1) - xScale.getPixelForValue(0));
        } else {
            bandWidth = chartArea.width;
        }

        ctx.save();
        // 柔和的淡蓝色调，半透明，作为"选中"区域背景
        ctx.fillStyle = 'rgba(70, 130, 180, 0.08)';
        ctx.fillRect(
            xCenter - bandWidth / 2,
            chartArea.top,
            bandWidth,
            chartArea.bottom - chartArea.top
        );
        ctx.restore();
    },
};
Chart.register(hoverBandPlugin);


// HTTP I/O 趋势图默认桶数（与后端 HTTP_HOURLY_WINDOW_HOURS 保持一致）。
// 前端 padToBuckets 以 arr.length 为事实来源——后端变更窗口大小时，前端无需同步改代码。
// 此处仅用作"首次初始化 / 后端无数据时"的兜底占位。
const HTTP_IO_TREND_DEFAULT_BUCKETS = 12;

/**
 * HTTP I/O 趋势图错误柱顶数值标注（Chart.js 原生不支持，afterDatasetsDraw 自绘）。
 * 只标注两个错误请求 dataset：
 *   [1] 入站错误（负值、柱体向零轴下方延伸，标签置于柱体下外端，琥珀深色）
 *   [3] 出站错误（正值、柱体向零轴上方延伸，标签置于柱体上外端，深红色）
 * 正常请求柱 [0]/[2] 不标注；错误数为 0 时柱高为 0，同样不标注，避免满屏数字。
 */
const httpIoErrorBarLabelsPlugin = {
    id: 'httpIoErrorBarLabels',
    afterDatasetsDraw(chart) {
        const labelSpecs = [
            { datasetIndex: 1, color: '#a16207', placement: 'bottom' },
            { datasetIndex: 3, color: '#b91c1c', placement: 'top' },
        ];
        const ctx = chart.ctx;
        ctx.save();
        ctx.font = '600 10px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
        ctx.textAlign = 'center';
        for (const spec of labelSpecs) {
            // 图例点击隐藏该 dataset 后柱体不再绘制，但 Chart.js 仍会更新其元素几何，
            // 不加可见性检查标签会残留悬浮；与柱体同步隐藏
            if (!chart.isDatasetVisible(spec.datasetIndex)) continue;
            const meta = chart.getDatasetMeta(spec.datasetIndex);
            const values = (chart.data.datasets[spec.datasetIndex] && chart.data.datasets[spec.datasetIndex].data) || [];
            if (!meta || !meta.data) continue;
            meta.data.forEach((el, index) => {
                const raw = Number(values[index]);
                if (!Number.isFinite(raw) || raw === 0) return;
                // 纵向 bar：y/base 为柱体两端像素；堆叠错误段的外端用 min/max 取，方向符号变化时仍成立
                const top = Math.min(el.y, el.base);
                const bottom = Math.max(el.y, el.base);
                const x = el.x;
                let y;
                if (spec.placement === 'top') {
                    y = top - 3;
                    ctx.textBaseline = 'bottom';
                } else {
                    y = bottom + 3;
                    ctx.textBaseline = 'top';
                }
                const text = String(Math.abs(raw));
                // 白色描边垫底，避免文字与网格线、柱体边缘重叠时发虚
                ctx.lineWidth = 3;
                ctx.strokeStyle = 'rgba(255, 255, 255, 0.88)';
                ctx.strokeText(text, x, y);
                ctx.fillStyle = spec.color;
                ctx.fillText(text, x, y);
            });
        }
        ctx.restore();
    },
};

function initHttpIoTrendChart() {
    const ctx = document.getElementById('http-io-trend-chart');
    if (!ctx) return;
    const labels = new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill('00');
    // i18n 辅助
    const t = (key, fallback) => (typeof i18n !== 'undefined' ? i18n.t(key) : fallback);
    // 字节折线颜色按方向区分，线型按报文方向区分：
    //   入站 = 蓝 #87ceeb；出站 = 绿 #98fb98
    //   请求体 = 实线；响应体 = 虚线（同一方向两条线同色）
    const INBOUND_BYTES_COLOR = '#87ceeb';
    const OUTBOUND_BYTES_COLOR = '#98fb98';
    const RESPONSE_LINE_DASH = [6, 4];
    httpIoTrendChart = new Chart(ctx.getContext('2d'), {
        type: 'bar',
        data: {
            labels,
            // 8 个 dataset：0-3 双向请求柱，4-7 双向流量线；入站负向、出站正向，流量线使用 y2 轴
            datasets: [
                {
                    label: t('monitor.metric.direction_inbound', '入站') + ' ' + t('monitor.metric.normal_requests', '正常'),
                    stack: 'request-direction',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(0),
                    backgroundColor: 'rgba(135, 206, 235, 0.75)',
                    borderColor: 'rgba(135, 206, 235, 1)',
                    borderWidth: 1,
                    borderRadius: 2,
                    maxBarThickness: 14,
                    yAxisID: 'y',
                },
                {
                    label: t('monitor.metric.direction_inbound', '入站') + ' ' + t('monitor.alert.error', '错误'),
                    stack: 'request-direction',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(0),
                    backgroundColor: 'rgba(251, 188, 4, 0.85)',
                    borderColor: 'rgba(251, 188, 4, 1)',
                    borderWidth: 1,
                    borderRadius: 2,
                    maxBarThickness: 14,
                    yAxisID: 'y',
                },
                {
                    label: t('monitor.metric.direction_outbound', '出站') + ' ' + t('monitor.metric.normal_requests', '正常'),
                    stack: 'request-direction',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(0),
                    backgroundColor: 'rgba(152, 251, 152, 0.75)',
                    borderColor: 'rgba(152, 251, 152, 1)',
                    borderWidth: 1,
                    borderRadius: 2,
                    maxBarThickness: 14,
                    yAxisID: 'y',
                },
                {
                    label: t('monitor.metric.direction_outbound', '出站') + ' ' + t('monitor.alert.error', '错误'),
                    stack: 'request-direction',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(0),
                    backgroundColor: 'rgba(219, 68, 55, 0.85)',
                    borderColor: 'rgba(219, 68, 55, 1)',
                    borderWidth: 1,
                    borderRadius: 2,
                    maxBarThickness: 14,
                    yAxisID: 'y',
                },
                {
                    label: t('monitor.metric.direction_inbound', '入站') + ' ' + t('monitor.metric.request_body', '请求体'),
                    type: 'line',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(null),
                    borderColor: INBOUND_BYTES_COLOR,
                    backgroundColor: INBOUND_BYTES_COLOR + '33',
                    borderWidth: 2,
                    pointRadius: 2,
                    pointHoverRadius: 4,
                    // 节点之间始终用直线段直连（tension:0 关闭平滑曲线）；
                    // spanGaps 让个别桶字节值缺失(null)时也跨接，不产生孤立节点
                    showLine: true,
                    tension: 0,
                    spanGaps: true,
                    fill: false,
                    yAxisID: 'y2',
                },
                {
                    label: t('monitor.metric.direction_inbound', '入站') + ' ' + t('monitor.metric.response_body', '响应体'),
                    type: 'line',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(null),
                    borderColor: INBOUND_BYTES_COLOR,
                    backgroundColor: INBOUND_BYTES_COLOR + '33',
                    borderWidth: 2,
                    borderDash: RESPONSE_LINE_DASH,
                    pointRadius: 2,
                    pointHoverRadius: 4,
                    // 节点之间始终用直线段直连（tension:0 关闭平滑曲线）；
                    // spanGaps 让个别桶字节值缺失(null)时也跨接，不产生孤立节点
                    showLine: true,
                    tension: 0,
                    spanGaps: true,
                    fill: false,
                    yAxisID: 'y2',
                },
                {
                    label: t('monitor.metric.direction_outbound', '出站') + ' ' + t('monitor.metric.request_body', '请求体'),
                    type: 'line',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(null),
                    borderColor: OUTBOUND_BYTES_COLOR,
                    backgroundColor: OUTBOUND_BYTES_COLOR + '33',
                    borderWidth: 2,
                    pointRadius: 2,
                    pointHoverRadius: 4,
                    // 节点之间始终用直线段直连（tension:0 关闭平滑曲线）；
                    // spanGaps 让个别桶字节值缺失(null)时也跨接，不产生孤立节点
                    showLine: true,
                    tension: 0,
                    spanGaps: true,
                    fill: false,
                    yAxisID: 'y2',
                },
                {
                    label: t('monitor.metric.direction_outbound', '出站') + ' ' + t('monitor.metric.response_body', '响应体'),
                    type: 'line',
                    data: new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(null),
                    borderColor: OUTBOUND_BYTES_COLOR,
                    backgroundColor: OUTBOUND_BYTES_COLOR + '33',
                    borderWidth: 2,
                    borderDash: RESPONSE_LINE_DASH,
                    pointRadius: 2,
                    pointHoverRadius: 4,
                    // 节点之间始终用直线段直连（tension:0 关闭平滑曲线）；
                    // spanGaps 让个别桶字节值缺失(null)时也跨接，不产生孤立节点
                    showLine: true,
                    tension: 0,
                    spanGaps: true,
                    fill: false,
                    yAxisID: 'y2',
                },
            ],
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: { duration: 400, easing: 'easeOutQuart' },
            // hover 高亮联动：悬停某 x 索引时，同档位所有 dataset 的 bar 同时进入 hover 状态
            interaction: { mode: 'index', intersect: false },
            // 监听鼠标事件：更新 hoverBandIndex 让 afterDraw 插件画区域高亮
            events: ['mousemove', 'mouseout', 'click', 'touchmove', 'touchend'],
            onHover: (event, activeEls, chart) => {
                if (activeEls.length > 0) {
                    // 任意一个被命中的元素的 datasetIndex 都行（同一档位索引一致）
                    chart._hoverBandIndex = activeEls[0].index;
                } else {
                    chart._hoverBandIndex = null;
                }
                chart.draw();
            },
            plugins: {
                hoverBand: { enabled: true },
                legend: {
                    display: false,
                },
                tooltip: {
                    // 悬停在某个时间档位时，聚合显示该档位所有 dataset 的值（4 bar + 2 line）
                    mode: 'index',
                    intersect: false,
                    padding: 10,
                    titleFont: { size: 11 },
                    bodyFont: { size: 11 },
                    footerFont: { size: 11 },
                    footerSpacing: 3,
                    callbacks: {
                        title: (items) => {
                            if (!items.length) return '';
                            return items[0].label + ':00';
                        },
                        // 默认 per-dataset 单行交给 footer 统一汇总输出
                        label: () => null,
                        footer: (items) => {
                            if (!items.length) return '';
                            // dataset 定义顺序：
                            //   [0]=入站正常(负向), [1]=入站错误(负向), [2]=出站正常(正向), [3]=出站错误(正向) (bar, 请求数)
                            //   [4]=入站请求体字节(api_requests.payload_size)
                            //   [5]=入站响应体字节(api_requests.response_size)
                            //   [6]=出站请求体字节(outbound_api_requests.payload_size)
                            //   [7]=出站响应体字节(outbound_api_requests.response_size)
                            // 字节按方向分两行紧凑展示，避免 8+ 行 tooltip 被 canvas 裁剪。
                            const get = (dsIdx) => {
                                const it = items.find(i => i.datasetIndex === dsIdx);
                                return it ? (Number(it.parsed.y) || 0) : 0;
                            };
                            const getBar = (dsIdx) => Math.abs(get(dsIdx));
                            const getByte = (dsIdx) => Math.abs(get(dsIdx));
                            const inNormal = getBar(0), inErrors = getBar(1);
                            const outNormal = getBar(2), outErrors = getBar(3);
                            const inReqBytes = getByte(4), inRespBytes = getByte(5);
                            const outReqBytes = getByte(6), outRespBytes = getByte(7);
                            const inTotal = inNormal + inErrors;
                            const outTotal = outNormal + outErrors;
                            const t = (key, fb) => (typeof i18n !== 'undefined' ? i18n.t(key) : fb);

                            const inErrRate = inTotal > 0 ? `${((inErrors / inTotal) * 100).toFixed(1)}%` : '';
                            const outErrRate = outTotal > 0 ? `${((outErrors / outTotal) * 100).toFixed(1)}%` : '';
                            const reqLabel = t('monitor.metric.request_body', '请求体');
                            const respLabel = t('monitor.metric.response_body', '响应体');

                            // 紧凑成组：tooltip 在固定高度卡片内渲染，行数过多会被 canvas 裁剪
                            return [
                                ``,
                                `● ${t('monitor.metric.direction_inbound', '入站')}  ${t('monitor.metric.normal_requests', '正常')}: ${inNormal} · ${t('monitor.alert.error', '错误')}: ${inErrors}`,
                                `   ${t('monitor.metric.total', '总计')}: ${inTotal} · ${t('monitor.metric.error_rate', '错误率')}: ${inErrRate || '—'}`,
                                `● ${t('monitor.metric.direction_outbound', '出站')}  ${t('monitor.metric.normal_requests', '正常')}: ${outNormal} · ${t('monitor.alert.error', '错误')}: ${outErrors}`,
                                `   ${t('monitor.metric.total', '总计')}: ${outTotal} · ${t('monitor.metric.error_rate', '错误率')}: ${outErrRate || '—'}`,
                                `● ${t('monitor.metric.bytes', '流量')}  ${t('monitor.metric.direction_inbound', '入站')} ${reqLabel}: ${_formatTooltipBytes(inReqBytes)} · ${respLabel}: ${_formatTooltipBytes(inRespBytes)}`,
                                `● ${t('monitor.metric.bytes', '流量')}  ${t('monitor.metric.direction_outbound', '出站')} ${reqLabel}: ${_formatTooltipBytes(outReqBytes)} · ${respLabel}: ${_formatTooltipBytes(outRespBytes)}`,
                            ];
                        },
                    },
                },
            },
            scales: {
                x: {
                    stacked: true,
                    grid: { display: false },
                    ticks: { maxRotation: 0, autoSkip: true, font: { size: 10 } },
                },
                y: {
                    stacked: true,
                    beginAtZero: true,
                    position: 'left',
                    grid: {
                        color: (context) => {
                            const value = context.tick && Number(context.tick.value);
                            return value === 0 ? 'rgba(15, 23, 42, 0.28)' : 'rgba(0,0,0,0.05)';
                        },
                        lineWidth: (context) => {
                            const value = context.tick && Number(context.tick.value);
                            return value === 0 ? 1.2 : 1;
                        },
                    },
                    ticks: {
                        precision: 0,
                        font: { size: 10 },
                        // 仅隐藏负向刻度的负号；数据仍为负值，柱体继续向零轴下方绘制
                        callback: (value) => Math.abs(Number(value)),
                    },
                    title: {
                        display: true,
                        text: `↑ ${t('monitor.metric.direction_outbound', '出站')} / ${t('monitor.metric.direction_inbound', '入站')} ↓ · ${t('monitor.metric.requests', '请求数')}`,
                        font: { size: 10 },
                        color: '#666',
                    },
                },
                y2: {
                    stacked: false,
                    position: 'right',
                    // 非对称量程下 y2 的 0 位可能与请求轴不同，仅突出显示流量轴自己的零位线。
                    // Chart.js 4 起 grid.drawBorder 已移除，隐藏轴线用 border.display
                    border: { display: false },
                    grid: {
                        color: (context) => {
                            const value = context.tick && Number(context.tick.value);
                            return value === 0 ? 'rgba(15, 23, 42, 0.18)' : 'rgba(0, 0, 0, 0)';
                        },
                        lineWidth: (context) => {
                            const value = context.tick && Number(context.tick.value);
                            return value === 0 ? 1 : 0;
                        },
                    },
                    // 双向字节轴：负向区域是入站流量、正向区域是出站流量；刻度只显示绝对值
                    ticks: {
                        precision: 0,
                        maxTicksLimit: 6,
                        font: { size: 10 },
                        callback: (v) => _formatShortBytes(Math.abs(Number(v))),
                    },
                    title: {
                        display: true,
                        text: `↑ ${t('monitor.metric.direction_outbound', '出站')} / ${t('monitor.metric.direction_inbound', '入站')} ↓ · ${t('monitor.metric.bytes', '流量')}`,
                        font: { size: 10 },
                        color: '#666',
                    },
                },
            },
        },
        plugins: [httpIoErrorBarLabelsPlugin],
    });

    _renderHttpIoTrendLegend(httpIoTrendChart);
}

/**
 * 渲染 HTTP I/O 图表的固定两行图例：前 4 个请求柱一行，后 4 条流量线一行。
 * 使用 HTML Grid 而非 Chart.js 自动换行，避免容器宽度变化导致每行数量不稳定。
 */
function _renderHttpIoTrendLegend(chart) {
    const container = document.getElementById('http-io-legend');
    if (!container || !chart) return;

    container.replaceChildren();

    chart.data.datasets.forEach((dataset, datasetIndex) => {
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'http-io-legend-item';
        item.dataset.datasetIndex = String(datasetIndex);
        item.title = dataset.label || '';
        item.setAttribute('aria-pressed', 'true');

        const icon = document.createElement('span');
        const isLine = dataset.type === 'line';
        icon.className = `http-io-legend-icon ${isLine ? 'is-line' : 'is-bar'}`;
        icon.setAttribute('aria-hidden', 'true');

        if (isLine) {
            icon.style.setProperty('--legend-color', dataset.borderColor || '#94a3b8');
            icon.style.setProperty('--legend-line-style', dataset.borderDash ? 'dashed' : 'solid');
            const line = document.createElement('span');
            line.className = 'http-io-legend-line';
            icon.appendChild(line);
        } else {
            icon.style.backgroundColor = dataset.backgroundColor || 'transparent';
            icon.style.borderColor = dataset.borderColor || 'currentColor';
        }

        const text = document.createElement('span');
        text.className = 'http-io-legend-text';
        text.textContent = dataset.label || '';

        item.append(icon, text);
        item.addEventListener('click', () => {
            const visible = chart.isDatasetVisible(datasetIndex);
            chart.getDatasetMeta(datasetIndex).hidden = visible;
            chart.update();
            item.classList.toggle('is-off', visible);
            item.setAttribute('aria-pressed', String(!visible));
        });

        container.appendChild(item);
    });
}

/**
 * 把字节数格式化成紧凑短单位（供 y2 轴 tick callback 使用），如 "1.5M"、"250K"、"819"。
 * 与 formatBytes 类似但更短：无 trailing 零、无空格分隔、B 省略。
 * 注意：全 0 数据时 Chart.js 线性轴可能生成 0~1 的小数刻度，必须兜住，
 * 否则 Math.log(0.2) 得到负指数会取到 undefined 单位（曾渲染出 "205undefined"）。
 */
function _formatShortBytes(bytes) {
    const v = Number(bytes);
    if (!Number.isFinite(v) || v <= 0) return '0';
    if (v < 1024) return String(Math.round(v));
    const k = 1024;
    const sizes = ['K', 'M', 'G', 'T'];
    // 指数 1→K 对应数组下标 0；clamp 到数组范围，防止超大值越界
    const idx = Math.min(sizes.length - 1, Math.floor(Math.log(v) / Math.log(k)) - 1);
    const num = v / Math.pow(k, idx + 1);
    return (num >= 10 ? String(Math.round(num)) : num.toFixed(1)) + sizes[idx];
}

/**
 * 汇总 hourly bucket 中某个字节键，供顶部“请求体/响应体”统计格使用。
 * 与趋势图共用 summary_24h.hourly，保证卡片总数、图表序列、请求总数同为 24h DB 聚合口径。
 */
function _sumHourlyBytes(hourly, key) {
    if (!Array.isArray(hourly)) return 0;
    return hourly.reduce((sum, bucket) => sum + (Number(bucket && bucket[key]) || 0), 0);
}

/**
 * 把字节数格式化成 tooltip 友好的带单位格式，如 "1.52 MB"、"256 B"、"—"（0 值）。
 */
function _formatTooltipBytes(bytes) {
    if (!bytes || bytes <= 0) return '—';
    return formatBytes(bytes);
}

/**
 * 更新 HTTP I/O 小时趋势图（请求柱与流量线均为双向：入站为负向、出站为正向；
 * 请求每侧拆分为正常+错误，流量每侧拆分为请求体+响应体，流量线绑定右侧 y2 轴）。
 *
 * hourly bucket 的两个通用字节键在两张表中的业务含义不同：
 *   inboundHourly（api_requests 表）
 *     inbound_bytes  = SUM(payload_size)  → 入站收到的请求体字节 → dataset[4]
 *     outbound_bytes = SUM(response_size) → 入站返回的响应体字节 → dataset[5]
 *   outboundHourly（outbound_api_requests 表，is_internal=0）
 *     inbound_bytes  = SUM(payload_size)  → 出站发出的请求体字节 → dataset[6]
 *     outbound_bytes = SUM(response_size) → 出站收到的响应体字节 → dataset[7]
 *
 * @param {Array} inboundHourly  - 入站 hourly bucket 数组，null/undefined 安全兜底
 * @param {Array} outboundHourly - 出站 hourly bucket 数组，null/undefined 安全兜底
 */
function updateHttpIoTrendChart(inboundHourly, outboundHourly) {
    if (!httpIoTrendChart) return;
    // 以实际传入数组长度为事实来源——后端变更窗口大小时，前端自动适配
    const pad = (arr) => (arr && arr.length > 0 ? arr : new Array(HTTP_IO_TREND_DEFAULT_BUCKETS).fill(null));
    const inbound = pad(inboundHourly);
    const outbound = pad(outboundHourly);
    // labels 从 hourly 数组直接提取，确保与数据数组索引一致（后端按 UTC 窗口起点生成，
    // 前端不再用本地时区自行计算，避免双重错位）
    const labels = inbound.map((h) => (h && h.hour) ? h.hour : '');
    httpIoTrendChart.data.labels = labels;
    // dataset 0/1 = 入站正常/错误，使用负值向 Y 轴下方绘制；
    // dataset 2/3 = 出站正常/错误，使用正值向 Y 轴上方绘制。
    httpIoTrendChart.data.datasets[0].data = inbound.map((h) => (h ? -Math.max(0, h.requests - h.errors) : 0));
    httpIoTrendChart.data.datasets[1].data = inbound.map((h) => (h ? -Math.max(0, h.errors || 0) : 0));
    httpIoTrendChart.data.datasets[2].data = outbound.map((h) => (h ? Math.max(0, h.requests - h.errors) : 0));
    httpIoTrendChart.data.datasets[3].data = outbound.map((h) => (h ? Math.max(0, h.errors || 0) : 0));
    // 字节线与同方向柱使用相同方向符号：入站为负向，出站为正向。
    // 入站/出站表的 inbound_bytes/outbound_bytes 业务含义见 JSDoc。
    httpIoTrendChart.data.datasets[4].data = inbound.map((h) => (h ? -(h.inbound_bytes || 0) : 0));
    httpIoTrendChart.data.datasets[5].data = inbound.map((h) => (h ? -(h.outbound_bytes || 0) : 0));
    httpIoTrendChart.data.datasets[6].data = outbound.map((h) => (h ? (h.inbound_bytes || 0) : 0));
    httpIoTrendChart.data.datasets[7].data = outbound.map((h) => (h ? (h.outbound_bytes || 0) : 0));

    // 请求柱按入站/出站各自峰值设置非对称 Y 轴。
    const requestInPeak = Math.max(0, ...inbound.map((h) => Number(h && h.requests) || 0));
    const requestOutPeak = Math.max(0, ...outbound.map((h) => Number(h && h.requests) || 0));

    // 流量线按方向使用 y2 轴的非对称量程。
    const byteInPeak = Math.max(
        0,
        ...inbound.map((h) => Math.max(Number(h && h.inbound_bytes) || 0, Number(h && h.outbound_bytes) || 0))
    );
    const byteOutPeak = Math.max(
        0,
        ...outbound.map((h) => Math.max(Number(h && h.inbound_bytes) || 0, Number(h && h.outbound_bytes) || 0))
    );

    // 让 y（请求数）和 y2（流量）两个轴共享相同的零位比例，保证 0 刻度在 canvas 上对齐。
    _applyAlignedDivergingScales(
        httpIoTrendChart.options.scales.y,
        httpIoTrendChart.options.scales.y2,
        requestInPeak, requestOutPeak,
        byteInPeak, byteOutPeak,
    );

    httpIoTrendChart.update('active');
}

// 更新overview页面的发送请求列表
function updateOverviewOutboundList(requests) {
    const listEl = document.getElementById('outbound-list');
    if (!listEl) return;
    
    if (requests.length === 0) {
        listEl.innerHTML = '<div class="no-data">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_outbound_requests') : '暂无发送请求') + '</div>';
        return;
    }
    
    listEl.innerHTML = requests.map(request => {
        const timestamp = new Date(request.timestamp * 1000).toLocaleString('zh-CN');
        const duration = (request.duration * 1000).toFixed(0);
        const statusClass = request.status_code >= 400 ? 'error' : (request.status_code >= 300 ? 'warning' : 'success');
        
        return `
            <div class="outbound-item">
                <div class="outbound-header">
                    <span class="method ${request.method.toLowerCase()}">${request.method}</span>
                    <span class="timestamp">${timestamp}</span>
                </div>
                <div class="outbound-url">${request.url}</div>
                <div class="outbound-footer">
                    <span class="status ${statusClass}">${request.status_code}</span>
                    <span class="duration">${duration}ms</span>
                </div>
            </div>
        `;
    }).join('');
}

// 页面卸载时清理定时器
window.addEventListener('beforeunload', function() {
    if (refreshInterval) {
        clearTimeout(refreshInterval);
    }
    if (titleAlertInterval) {
        clearInterval(titleAlertInterval);
    }
});

// 监控内存使用
function monitorMemoryUsage() {
    if (performance && performance.memory) {
        const memory = performance.memory;
        console.log('Memory usage:', {
            used: (memory.usedJSHeapSize / 1024 / 1024).toFixed(2) + ' MB',
            total: (memory.totalJSHeapSize / 1024 / 1024).toFixed(2) + ' MB',
            limit: (memory.jsHeapSizeLimit / 1024 / 1024).toFixed(2) + ' MB'
        });
    }
}

// 定期监控内存使用
const memoryMonitorInterval = setInterval(monitorMemoryUsage, 60000); // 每分钟检查一次

// 页面卸载时清理内存监控定时器
window.addEventListener('beforeunload', function() {
    if (memoryMonitorInterval) {
        clearInterval(memoryMonitorInterval);
    }
});

// 显示日志详细信息 - 优化版本
async function showLogDetail(index) {
    // 如果用户不活动，不发送请求
    if (isInactive) {
        console.log('用户不活动，跳过日志详情获取');
        return;
    }
    
    const logs = window.logsData || [];
    if (!logs[index]) return;
    
    // 清理之前的模态框（单例模式）
    if (logDetailModal) {
        try {
            document.body.removeChild(logDetailModal);
        } catch (e) {
            console.warn('移除旧日志详情模态框失败:', e);
        }
        logDetailModal = null;
    }
    
    // 获取完整的日志数据（包含所有级别，包括DEBUG）
    let allLogs = [];
    try {
        const response = await fetch(`${API_BASE}/logs?limit=200`);
        const data = await response.json();
        // 按时间倒序排列
        allLogs = data.logs.sort((a, b) => b.timestamp - a.timestamp);
    } catch (error) {
        console.error('获取完整日志失败:', error);
        allLogs = logs;
    }
    
    // 找到当前选中日志在完整数据中的索引
    const selectedLog = logs[index];
    const selectedLogIndex = allLogs.findIndex(log => 
        log.timestamp === selectedLog.timestamp && 
        log.module === selectedLog.module && 
        log.message === selectedLog.message
    );
    
    // 计算前后各10条日志的范围
    const startIndex = Math.max(0, selectedLogIndex - 10);
    const endIndex = Math.min(allLogs.length - 1, selectedLogIndex + 10);
    const surroundingLogs = allLogs.slice(startIndex, endIndex + 1);
    
    // 创建模态框
    logDetailModal = document.createElement('div');
    logDetailModal.className = 'modal';
    logDetailModal.innerHTML = `
        <div class="modal-overlay" onclick="hideLogDetail()"></div>
        <div class="modal-content">
            <div class="modal-header">
                <h3>${typeof i18n !== 'undefined' ? i18n.t('monitor.card.scheduler_detail') : '日志详细信息'}</h3>
                <div class="modal-header-actions">
                    <select id="modal-log-level" onchange="filterModalLogs(this.value, ${selectedLogIndex})" style="margin-right: 12px; padding: 4px 8px; border: 1px solid #e8e8e8; border-radius: 4px;">
                        <option value="">${typeof i18n !== 'undefined' ? i18n.t('monitor.log_level.all_with_debug') : '全部级别 (含DEBUG)'}</option>
                        <option value="error">${typeof i18n !== 'undefined' ? i18n.t('monitor.log_level.error') : '错误日志'}</option>
                        <option value="warning">${typeof i18n !== 'undefined' ? i18n.t('monitor.log_level.warning') : '警告日志'}</option>
                        <option value="info">${typeof i18n !== 'undefined' ? i18n.t('monitor.log_level.info') : '信息日志'}</option>
                        <option value="debug">${typeof i18n !== 'undefined' ? i18n.t('monitor.log_level.debug') : '调试日志'}</option>
                    </select>
                    <button class="close-btn" onclick="hideLogDetail()">&times;</button>
                </div>
            </div>
            <div class="modal-body" style="max-height: 75vh; overflow-y: auto;">
                <div class="log-detail-section">
                    <h4>选中日志</h4>
                    <div class="log-detail-item selected">
                        ${formatLogDetail(selectedLog, selectedLogIndex, selectedLogIndex)}
                    </div>
                </div>
                <div class="log-detail-section">
                    <h4>前后关联日志</h4>
                    <div class="surrounding-logs" id="surrounding-logs-container">
                        ${surroundingLogs.map((log, i) => {
                            const actualIndex = startIndex + i;
                            const isSelected = actualIndex === selectedLogIndex;
                            return `
                                <div class="log-detail-item ${isSelected ? 'selected' : ''}" data-log-level="${log.level}">
                                    ${formatLogDetail(log, actualIndex, selectedLogIndex)}
                                </div>
                            `;
                        }).join('')}
                    </div>
                </div>
            </div>
        </div>
    `;
    
    document.body.appendChild(logDetailModal);
    
    // 阻止背景滚动
    document.body.style.overflow = 'hidden';
    
    // 使用局部语法高亮
    highlightCodeBlocks(logDetailModal);
    
    // 保存完整日志数据到模态框元素上
    logDetailModal.dataset.allLogs = JSON.stringify(allLogs);
    logDetailModal.dataset.selectedLogIndex = selectedLogIndex;
}

// 筛选模态框中的日志 - 优化版本
function filterModalLogs(level, selectedLogIndex) {
    if (!logDetailModal) return;
    
    const allLogs = JSON.parse(logDetailModal.dataset.allLogs);
    
    // 计算前后各10条日志的范围
    const startIndex = Math.max(0, selectedLogIndex - 10);
    const endIndex = Math.min(allLogs.length - 1, selectedLogIndex + 10);
    let surroundingLogs = allLogs.slice(startIndex, endIndex + 1);
    
    // 根据级别筛选
    if (level) {
        surroundingLogs = surroundingLogs.filter(log => log.level === level);
    }
    
    // 更新显示
    const container = document.getElementById('surrounding-logs-container');
    if (container) {
        container.innerHTML = surroundingLogs.map((log, i) => {
            const actualIndex = allLogs.findIndex(l => 
                l.timestamp === log.timestamp && 
                l.module === log.module && 
                l.message === log.message
            );
            const isSelected = actualIndex === selectedLogIndex;
            return `
                <div class="log-detail-item ${isSelected ? 'selected' : ''}" data-log-level="${log.level}">
                    ${formatLogDetail(log, actualIndex, selectedLogIndex)}
                </div>
            `;
        }).join('');
        
        // 使用局部语法高亮
        highlightCodeBlocks(logDetailModal);
    }
}

// 隐藏日志详情模态框
function hideLogDetail() {
    if (logDetailModal) {
        try {
            // 清理语法高亮产生的额外元素
            const codeBlocks = logDetailModal.querySelectorAll('code');
            codeBlocks.forEach(block => {
                block.innerHTML = block.textContent;
            });
            
            document.body.removeChild(logDetailModal);
            logDetailModal = null;
        } catch (e) {
            console.warn('移除日志详情模态框失败:', e);
            logDetailModal = null;
        }
    }
    
    // 恢复背景滚动
    document.body.style.overflow = '';
}

// HTML转义函数，防止XSS攻击
function escapeHtml(text) {
    return text
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

// 格式化日志详细信息
function formatLogDetail(log, index, selectedIndex) {
    const date = new Date(log.timestamp * 1000);
    const timeStr = `${date.getFullYear()}-${(date.getMonth()+1).toString().padStart(2,'0')}-${date.getDate().toString().padStart(2,'0')} ${date.getHours().toString().padStart(2,'0')}:${date.getMinutes().toString().padStart(2,'0')}:${date.getSeconds().toString().padStart(2,'0')}.${date.getMilliseconds().toString().padStart(3,'0')}`;
    
    // 计算相对编号：选中的为0，早先为负数，晚为正数
    const relativeIndex = selectedIndex !== undefined ? index - selectedIndex : index;
    
    // 转义日志内容，防止HTML/JS注入
    const escapedMessage = escapeHtml(log.message || '');
    const escapedTraceback = log.traceback ? escapeHtml(log.traceback) : '';
    
    return `
        <div class="log-detail-header">
            <div class="log-detail-info">
                <span class="log-detail-index">#${relativeIndex}</span>
                <span class="log-level-badge ${log.level}">${log.level.toUpperCase()}</span>
                <span class="log-detail-module">${log.module}</span>
                <span class="log-detail-time">${timeStr}</span>
            </div>
        </div>
        <div class="log-detail-message">
            <pre><code class="language-text">${escapedMessage}</code></pre>
        </div>
        ${escapedTraceback ? `
        <div class="log-detail-traceback">
            <h5>堆栈跟踪</h5>
            <pre><code class="language-python">${escapedTraceback}</code></pre>
        </div>
        ` : ''}
    `;
}

// 刷新DeadLetter队列统计
async function refreshDeadLetterStats() {
    try {
        const response = await fetch(`${API_BASE}/dead-letter`);
        const data = await response.json();
        updateDeadLetterDisplay(data);
    } catch (error) {
        console.error('获取DeadLetter队列数据失败:', error);
    }
}

// 清空DeadLetter队列
async function clearDeadLetters() {
    try {
        const response = await fetch(`${API_BASE}/dead-letter/clear`, {
            method: 'POST'
        });
        const data = await response.json();
        if (data.success) {
            refreshDeadLetterStats();
            showNotification(typeof i18n !== 'undefined' ? i18n.t('monitor.success.dl_cleared') : 'DeadLetter队列已清空', 'success');
        } else {
            showNotification(typeof i18n !== 'undefined' ? i18n.t('monitor.error.clear_dl_failed') : '清空DeadLetter队列失败', 'error');
        }
    } catch (error) {
        console.error('清空DeadLetter队列失败:', error);
        showNotification(typeof i18n !== 'undefined' ? i18n.t('monitor.error.clear_dl_failed') : '清空DeadLetter队列失败', 'error');
    }
}

// 更新DeadLetter队列显示
function updateDeadLetterDisplay(data) {
    const deadLetters = data.dead_letters || [];
    const total = deadLetters.length;
    const recent = deadLetters.length > 0 ? formatDateTime(deadLetters[0].timestamp) : '--';
    const successRate = data.success_rate || 0;
    
    // 更新汇总数据
    const totalEl = document.getElementById('dead-letter-total');
    if (totalEl) totalEl.textContent = total;
    
    const recentEl = document.getElementById('dead-letter-recent');
    if (recentEl) recentEl.textContent = recent;
    
    const rateEl = document.getElementById('dead-letter-success-rate');
    if (rateEl) rateEl.textContent = successRate.toFixed(2) + '%';
    
    // 更新DeadLetter列表
    const tbody = document.getElementById('dead-letter-tbody');
    if (tbody) {
        if (deadLetters.length === 0) {
            tbody.innerHTML = '<tr><td colspan="7" class="empty-state">' + (typeof i18n !== 'undefined' ? i18n.t('monitor.status.no_dead_letters') : '暂无DL') + '</td></tr>';
            return;
        }
        
        // 使用文档片段进行批量DOM操作
        const fragment = document.createDocumentFragment();
        deadLetters.forEach(letter => {
            const tr = document.createElement('tr');
            tr.innerHTML = `
                <td>${letter.id}</td>
                <td>${letter.event_type}</td>
                <td>${formatDateTime(letter.timestamp)}</td>
                <td>${letter.event_data.database || 'unknown'}</td>
                <td>${letter.event_data.table || 'unknown'}</td>
                <td class="error-message">${letter.error_message}</td>
                <td>
                    <button class="btn btn-small" onclick="reprocessDeadLetter('${letter.id}')">${typeof i18n !== 'undefined' ? i18n.t('monitor.dl.reprocess') : '重新处理'}</button>
                </td>
            `;
            fragment.appendChild(tr);
        });
        
        // 清空并添加新内容
        tbody.innerHTML = '';
        tbody.appendChild(fragment);
    }
}

// 重新处理DeadLetter
async function reprocessDeadLetter(letterId) {
    try {
        const response = await DbAdminAuth.fetch(`${API_BASE}/dead-letter/reprocess/${letterId}`, {
            method: 'POST'
        });
        const data = await response.json();
        if (data.success) {
            refreshDeadLetterStats();
            showNotification(typeof i18n !== 'undefined' ? i18n.t('monitor.dl.reprocess_success') : 'DeadLetter重新处理成功', 'success');
        } else {
            showNotification(typeof i18n !== 'undefined' ? i18n.t('monitor.dl.reprocess_failed') : 'DeadLetter重新处理失败', 'error');
        }
    } catch (error) {
        console.error('重新处理DeadLetter失败:', error);
        showNotification(typeof i18n !== 'undefined' ? i18n.t('monitor.dl.reprocess_failed') : '重新处理DeadLetter失败', 'error');
    }
}

// 显示通知
function showNotification(message, type) {
    // 创建通知元素
    const notification = document.createElement('div');
    notification.className = `notification ${type}`;
    notification.textContent = message;
    
    // 添加到页面
    document.body.appendChild(notification);
    
    // 显示通知
    setTimeout(() => {
        notification.classList.add('show');
    }, 10);
    
    // 3秒后隐藏通知
    setTimeout(() => {
        notification.classList.remove('show');
        setTimeout(() => {
            document.body.removeChild(notification);
        }, 300);
    }, 3000);
}

// 获取DeadLetter队列数据
async function fetchDeadLetterStats() {
    try {
        const response = await fetch(`${API_BASE}/dead-letter`);
        const data = await response.json();
        updateDeadLetterDisplay(data);
    } catch (error) {
        console.error('获取DeadLetter队列数据失败:', error);
    }
}

// 在数据库页面刷新时获取数据库详细信息
async function refreshDatabasePage() {
    await fetchDatabaseDetail();
}

// 更新事件辅助模块显示
function updateEventHelpersDisplay(data) {
    if (!data) return;
    
    // 回调跟踪器
    if (data.callback_tracker) {
        const tracker = data.callback_tracker;
        getElement('callback-pending').textContent = tracker.pending_count || 0;
        getElement('callback-max-retries').textContent = tracker.max_retries || 3;
        getElement('callback-pending-retries').textContent = tracker.total_pending_retries || 0;
    }
    
    // DeadLetter队列
    if (data.dead_letter_queue) {
        const dlq = data.dead_letter_queue;
        getElement('dlq-pending').textContent = dlq.pending_count || 0;
        getElement('dlq-total').textContent = dlq.total_event_count || 0;
        getElement('dlq-file-size').textContent = formatFileSize(dlq.total_file_size || 0);
        getElement('dlq-running').textContent = dlq.running ? '🟢' : '🔴';
        
        // 更新DeadLetter队列详细信息区域
        const totalEl = document.getElementById('dead-letter-total');
        if (totalEl) totalEl.textContent = dlq.total_event_count || 0;
        
        const recentEl = document.getElementById('dead-letter-recent');
        if (recentEl) recentEl.textContent = '-';
        
        const rateEl = document.getElementById('dead-letter-success-rate');
        if (rateEl) rateEl.textContent = '100%';
    }
    
    // 事件去重器
    if (data.event_deduplicator) {
        const deduplicator = data.event_deduplicator;
        getElement('deduplicator-total').textContent = deduplicator.total_entries || 0;
        getElement('deduplicator-active').textContent = deduplicator.active_entries || 0;
        getElement('deduplicator-ttl').textContent = deduplicator.ttl || 300;
        getElement('deduplicator-max').textContent = deduplicator.max_entries || 100000;
    }
}

// 格式化文件大小
function formatFileSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(2) + ' KB';
    if (bytes < 1024 * 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(2) + ' MB';
    return (bytes / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
}

// ==================== 死锁监控相关函数 ====================

// 获取死锁统计数据
async function fetchDeadlockStats() {
    try {
        const response = await fetch(`${API_BASE}/deadlock/stats`);
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        const data = await response.json();
        updateDeadlockDisplay(data);
    } catch (error) {
        console.error('获取死锁统计数据失败:', error);
    }
}

// 更新死锁监控显示
function updateDeadlockDisplay(data) {

    // 缓存死锁汇总，交由数据库页 #db-detail-badge 合并渲染（账套健康由 updateDatabaseDetailDisplay 汇入）
    _deadlockSummary = (data && data.summary) ? data.summary : null;
    updateDbDetailMergedBadge();
    
    // 缓存死锁数据供账套列表 join，并刷新已渲染的账套表格
    _deadlockDbMap = data.databases || {};
    if (_dbDetailData) {
        updateDatabaseDetailDisplay(_dbDetailData);
    }
    
    // 更新告警列表
    const alertsContainer = getElement('deadlock-alerts');
    const alertsList = getElement('deadlock-alert-list');
    
    if (alertsContainer && alertsList && data.alerts && data.alerts.length > 0) {
        alertsContainer.style.display = 'block';
        alertsList.innerHTML = '';
        
        data.alerts.forEach(alert => {
            const alertDiv = document.createElement('div');
            alertDiv.className = `alert-item ${alert.level}`;
            alertDiv.innerHTML = `
                <span class="alert-icon">${alert.level === 'critical' ? '🚨' : '⚠️'}</span>
                <span class="alert-message">${alert.message}</span>
            `;
            alertsList.appendChild(alertDiv);
        });
    } else if (alertsContainer) {
        alertsContainer.style.display = 'none';
    }
}


// ========== 重启服务功能已下线 ==========
// 重启入口迁移至 om 页部署页签（token 鉴权桥接 /monitor/api/restart），
// 此处仅保留 Escape 关闭告警弹窗的快捷键。

document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') {
        closeAlertsModal();
    }
});

// ==================== MySQL 服务端指标（实例级窗口差分 + digest 双榜） ====================
// 数据来自独立只读接口 /monitor/api/database/server-metrics/*，
// 与账套级 /database（应用 Hook 口径）互补：本模块是 MySQL 服务端全来源实例指标。
const DB_SERVER_LATEST_URL = `${API_BASE}/database/server-metrics/latest?digest_limit=50&active_hours=24`;
const DB_SERVER_HISTORY_BASE = `${API_BASE}/database/server-metrics/history`;
const DB_SERVER_REFRESH_MS = 60000;

let dbServerTrendChart = null;
let _dbServerLatest = null;
let _dbServerHistory = [];
let _dbServerHistoryHours = 1;
let _digestTab = 'recent';
let _dbServerTimerStarted = false;

function dbSrvT(key, fallback) {
    return typeof i18n !== 'undefined' ? i18n.t(key) : fallback;
}

function dbSrvNum(value, digits = 0) {
    if (value === null || value === undefined || value === '') return '--';
    const n = Number(value);
    if (Number.isNaN(n)) return '--';
    return n.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function dbSrvFormatBytes(value) {
    if (value === null || value === undefined) return '--';
    const n = Number(value);
    if (Number.isNaN(n)) return '--';
    if (n >= 1024 * 1024 * 1024) return `${(n / 1024 / 1024 / 1024).toFixed(1)} GB`;
    if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(0)} MB`;
    if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
    return `${n} B`;
}

function dbSrvFormatMs(value) {
    if (value === null || value === undefined || value === '') return '--';
    const n = Number(value);
    if (Number.isNaN(n)) return '--';
    if (n >= 1000) return `${(n / 1000).toFixed(2)} s`;
    return `${n.toFixed(1)} ms`;
}

function dbSrvFormatAge(hours) {
    if (hours === null || hours === undefined || hours === '') return '--';
    const h = Number(hours);
    if (Number.isNaN(h)) return '--';
    if (h < 1) return `${Math.max(1, Math.round(h * 60))}m`;
    if (h < 48) return `${h.toFixed(1)}h`;
    return `${(h / 24).toFixed(1)}d`;
}

function dbSrvHm(ts) {
    if (!ts) return '';
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return '';
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

// 月-日 时:分（撞库首次尝试等需跨天区分的场景）
function dbSrvMdhm(ts) {
    if (!ts) return '--';
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return '--';
    return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} `
        + `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

// 比率最小分母阈值（与后端 DB_ABORTED_MIN_CONNECTIONS 默认值一致）
const DBSRV_MIN_SAMPLE = 20;

// TCP 层探针噪声剔除：Connection_errors_peer_address 增量是「TCP 半握手即断」的连接
// （典型为 SLB 健康检查探针），同时计入 Aborted_connects 与 Connections；计算中止率时
// 分子分母同步扣除。完成三次握手的真异常（认证失败等）不进该计数器，仍正常计率。
// peerKnown 标记字段是否真实存在：旧快照/旧部署（采集库未迁移出 peer 列）时为 false，
// 此时 peer 按 0 处理（口径退回原始值），但调用方须显式提示「未剔除探针」，避免把
// 含健康检查探针噪声的原始比率当真值染红告警。
function dbSrvEffectiveWindow(s) {
    if (!s) return null;
    const useRoll = (s.roll_connections_delta !== null && s.roll_connections_delta !== undefined);
    const connRaw = Number(useRoll ? s.roll_connections_delta : s.connections_delta);
    const abortedRaw = Number(useRoll ? s.roll_aborted_connects_delta : s.aborted_connects_delta);
    const peerField = useRoll ? s.roll_peer_address_errors_delta : s.peer_address_errors_delta;
    // 字段缺失（null/undefined）与字段值为 0 严格区分：前者为旧库未迁移，后者为真无探针
    const peerKnown = peerField !== null && peerField !== undefined;
    const peerRaw = Number(peerKnown ? peerField : 0);
    if (Number.isNaN(connRaw) || Number.isNaN(abortedRaw) || Number.isNaN(peerRaw)) return null;
    const peer = Math.max(0, peerRaw);
    return {
        conn: Math.max(0, connRaw - peer),
        aborted: Math.max(0, abortedRaw - peer),
        peer: peer,
        peerKnown: peerKnown,
    };
}

function dbSrvRatioPercent(status) {
    if (!status) return null;
    // 剔除探针噪声后按有效样本量重新判定最小分母闸门（探针会虚增原始分母）
    const eff = dbSrvEffectiveWindow(status);
    if (!eff) return null;
    if (eff.conn >= DBSRV_MIN_SAMPLE) {
        const pct = (eff.aborted / eff.conn) * 100;
        return Number.isNaN(pct) ? null : pct;
    }
    return null;
}

// 初始化实例指标趋势图（柱：窗口新建连接；线：运行线程 / 窗口中止率双轴）
function initDbServerTrendChart() {
    const ctx = document.getElementById('db-server-trend-chart');
    if (!ctx || dbServerTrendChart || typeof Chart === 'undefined') return;

    dbServerTrendChart = new Chart(ctx, {
        type: 'bar',
        data: {
            labels: [],
            datasets: [
                {
                    type: 'bar',
                    label: dbSrvT('monitor.chart.conn_delta', '新建连接(窗口)'),
                    data: [],
                    yAxisID: 'y',
                    backgroundColor: 'rgba(24, 144, 255, 0.25)',
                    borderColor: '#1890ff',
                    borderWidth: 1,
                    barPercentage: 0.6,
                    order: 3
                },
                {
                    type: 'line',
                    label: dbSrvT('monitor.chart.threads_running', '运行线程'),
                    data: [],
                    yAxisID: 'y',
                    borderColor: '#fa8c16',
                    backgroundColor: 'rgba(250, 140, 22, 0.10)',
                    borderWidth: 2,
                    pointRadius: 2,
                    tension: 0.25,
                    order: 2
                },
                {
                    type: 'line',
                    label: dbSrvT('monitor.chart.abort_ratio', '窗口中止率(%)'),
                    data: [],
                    yAxisID: 'y1',
                    borderColor: '#ef4444',
                    backgroundColor: 'rgba(239, 68, 68, 0.08)',
                    borderWidth: 2,
                    pointRadius: 2,
                    tension: 0.25,
                    spanGaps: false,
                    order: 1
                }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
                legend: { position: 'top', labels: { boxWidth: 12, font: { size: 11 } } },
                tooltip: {
                    callbacks: {
                        label(item) {
                            const label = item.dataset.label || '';
                            const v = item.parsed.y;
                            if (v === null || v === undefined) return `${label}: --`;
                            if (item.dataset.yAxisID === 'y1') return `${label}: ${v.toFixed(3)}%`;
                            return `${label}: ${v}`;
                        }
                    }
                }
            },
            scales: {
                x: {
                    ticks: { font: { size: 10 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 12 }
                },
                y: {
                    beginAtZero: true,
                    position: 'left',
                    title: { display: true, text: dbSrvT('monitor.chart.axis_count', '连接 / 线程'), font: { size: 11 } },
                    ticks: { font: { size: 10 } }
                },
                y1: {
                    beginAtZero: true,
                    position: 'right',
                    title: { display: true, text: '%', font: { size: 11 } },
                    grid: { drawOnChartArea: false },
                    ticks: { font: { size: 10 }, callback: (v) => `${v}%` }
                }
            }
        }
    });
}

function renderDbServerTrend() {
    if (!dbServerTrendChart) return;
    const rows = _dbServerHistory || [];
    dbServerTrendChart.data.labels = rows.map((r) => dbSrvHm(r.timestamp));
    const datasets = dbServerTrendChart.data.datasets;
    // 柱：窗口新建连接——优先用滚动窗口 Δ（与比率同口径），回退单轮
    datasets[0].data = rows.map((r) => {
        const v = (r.roll_connections_delta !== null && r.roll_connections_delta !== undefined)
            ? r.roll_connections_delta : r.connections_delta;
        return (v === null || v === undefined) ? null : v;
    });
    datasets[1].data = rows.map((r) => (r.threads_running === null || r.threads_running === undefined) ? null : r.threads_running);
    const ratioValues = rows.map((r) => {
        // 剔除探针噪声后的有效中止率（与卡片/徽章同口径），样本不足的点为 null 断线；
        // peer 字段缺失的旧快照（peerKnown=false）原口径比率不可信，与卡片降级语义一致，断线处理
        const eff = dbSrvEffectiveWindow(r);
        if (eff && eff.peerKnown === false) return null;
        const pct = dbSrvRatioPercent(r);
        return (pct === null || pct === undefined || Number.isNaN(pct)) ? null : Number(pct.toFixed(3));
    });
    // 整个时间窗内都没有合格比率点（低流量实例常见）时，隐藏中止率数据集与右侧 % 轴，避免空轴误导
    const hasRatio = ratioValues.some((v) => v !== null);
    datasets[2].data = ratioValues;
    datasets[2].hidden = !hasRatio;
    if (dbServerTrendChart.options.scales && dbServerTrendChart.options.scales.y1) {
        dbServerTrendChart.options.scales.y1.display = hasRatio;
    }
    dbServerTrendChart.update('none');
}

function _setCardText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

// 渲染 6 个实例指标卡 + 数据库页头部徽标
function updateDbServerCards(data) {
    const s = data ? data.status : null;

    if (!s) {
        _setCardText('db-srv-abort-ratio', '--');
        _setCardText('db-srv-threads', '--');
        _setCardText('db-srv-conn-delta', '--');
        _setCardText('db-srv-deadlocks', '--');
        _setCardText('db-srv-fsync', '--');
        _setCardText('db-srv-bp', '--');
        const note = document.getElementById('db-srv-abort-note');
        if (note) {
            note.textContent = data && data.error
                ? dbSrvT('monitor.status.collect_failed', '采集异常')
                : dbSrvT('monitor.status.no_data', '暂无数据');
        }
        updateDbServerBadge(data);
        return;
    }

    // 滚动窗口中止连接率（默认 10 分钟累计）：样本不足（滚动窗口新连接低于分母阈值）必须显式提示，
    // 禁止展示 0% 或单轮伪比率；长连接池下单轮 n=2~5，必须用滚动窗口累计 n 才有统计意义。
    const ratioEl = document.getElementById('db-srv-abort-ratio');
    const pct = dbSrvRatioPercent(s);
    if (ratioEl) {
        if (pct === null) {
            // 样本不足分支：用剔除探针后的有效 Δ 值判断（探针噪声不参与结论），eff 缺失时回退原口径
            const eff = dbSrvEffectiveWindow(s);
            const cDelta = eff ? eff.conn : Number(s.roll_connections_delta ?? s.connections_delta ?? 0);
            const aDelta = eff ? eff.aborted : Number(s.roll_aborted_connects_delta ?? s.aborted_connects_delta ?? 0);
            if (aDelta === 0) {
                // 零中止：0% 是确定结论，按正常大字渲染，与其他比率卡片字号字重对齐
                ratioEl.classList.remove('metric-value--note');
                ratioEl.textContent = '0%';
                ratioEl.style.color = 'var(--success-color)';
            } else {
                // 有中止但分母低于阈值（<20）：小样本比率波动大不可信，显式提示
                ratioEl.classList.add('metric-value--note');
                ratioEl.textContent = dbSrvT('monitor.status.insufficient_sample_with_conn',
                    '样本不足（窗口仅新建 {n} 条连接）').replace('{n}', dbSrvNum(cDelta));
                ratioEl.style.color = 'var(--text-secondary)';
            }
        } else {
            ratioEl.classList.remove('metric-value--note');
            // peer 字段缺失（旧库未迁移/旧部署）：当前比率未剔除健康检查探针噪声，
            // 不得按真实异常染红告警，降级为次级色并附「含探针」提示，避免误导
            const effRatio = dbSrvEffectiveWindow(s);
            const probeUnknown = effRatio && effRatio.peerKnown === false;
            ratioEl.textContent = probeUnknown
                ? `${pct.toFixed(2)}% · ${dbSrvT('monitor.status.abort_ratio_probe_unknown', '含探针(未剔除)')}`
                : `${pct.toFixed(2)}%`;
            ratioEl.style.color = probeUnknown
                ? 'var(--text-secondary)'
                : pct >= 5 ? 'var(--error-color)' : pct >= 1 ? 'var(--warning-color)' : 'var(--success-color)';
        }
    }
    // 注释小字：优先展示滚动窗口 Δ 值与跨度，回退单轮（兼容旧快照）
    const rollConnDelta = (s.roll_connections_delta !== null && s.roll_connections_delta !== undefined)
        ? s.roll_connections_delta : s.connections_delta;
    const rollAbortedDelta = (s.roll_aborted_connects_delta !== null && s.roll_aborted_connects_delta !== undefined)
        ? s.roll_aborted_connects_delta : s.aborted_connects_delta;
    const rollWindowSec = (s.roll_window_seconds !== null && s.roll_window_seconds !== undefined)
        ? s.roll_window_seconds : s.interval_seconds;
    // 探针噪声透明化：滚动/单轮窗口存在 peer 增量时附加 ΔProbe，提示红值来源可解释；
    // peer 字段缺失时标注「未剔除探针」口径提示，与卡片大字保持一致
    const effNote = dbSrvEffectiveWindow(s);
    const probeUnknownNote = effNote && effNote.peerKnown === false;
    _setCardText('db-srv-abort-note',
        `ΔAborted ${dbSrvNum(rollAbortedDelta)} / ΔConn ${dbSrvNum(rollConnDelta)} · ${dbSrvNum(rollWindowSec, 0)}s`
        + (effNote && effNote.peer > 0 ? ` · ΔProbe ${dbSrvNum(effNote.peer)}` : '')
        + (probeUnknownNote ? ` · ${dbSrvT('monitor.status.abort_ratio_probe_unknown', '含探针(未剔除)')}` : ''));

    _setCardText('db-srv-threads', `${dbSrvNum(s.threads_running)} / ${dbSrvNum(s.threads_connected)}`);
    _setCardText('db-srv-threads-note',
        `max_used ${dbSrvNum(s.max_used_connections)} / max ${dbSrvNum(s.max_connections)}`);

    _setCardText('db-srv-conn-delta',
        `${dbSrvNum(s.connections_delta)} / ${dbSrvNum(s.aborted_connects_delta)}`);
    _setCardText('db-srv-conn-note', `Aborted_clients Δ ${dbSrvNum(s.aborted_clients_delta)}`);

    _setCardText('db-srv-deadlocks',
        `${dbSrvNum(s.deadlocks_delta)} / ${dbSrvNum(s.row_lock_waits_delta)}`);
    _setCardText('db-srv-deadlocks-note', `lock_timeout Δ ${dbSrvNum(s.lock_timeouts_delta)}`);

    const fsyncEl = document.getElementById('db-srv-fsync');
    const fsyncTotal = Number(s.data_pending_fsyncs || 0) + Number(s.redo_pending_fsyncs || 0);
    if (fsyncEl) {
        fsyncEl.textContent = `${dbSrvNum(s.data_pending_fsyncs)} / ${dbSrvNum(s.redo_pending_fsyncs)}`;
        fsyncEl.style.color = fsyncTotal > 0 ? 'var(--error-color)' : '';
    }
    _setCardText('db-srv-fsync-note', `pending_writes ${dbSrvNum(s.redo_pending_writes)}`);

    _setCardText('db-srv-bp', dbSrvFormatBytes(s.buffer_pool_size_bytes));
    _setCardText('db-srv-bp-note', `wait_free Δ ${dbSrvNum(s.buffer_pool_wait_free_delta)}`);

    updateDbServerBadge(data);
}

// 数据库页头部实例徽标（MySQL 宿主机 OS·架构 + 连接质量着色，详情放 title）
// 结构：#db-server-badge-text（宿主机 OS·架构） · 🕐 #db-server-uptime-usage（MySQL 实例运行时长）
// 注意：MySQL 是独立远程宿主机（非应用宿主机），纯 MySQL 协议只能拿到编译目标 OS/架构，
//       真实 CPU 核数/内存/开机时间拿不到；版本号挪入 tooltip 避免徽章过宽。
function updateDbServerBadge(data) {
    const badge = document.getElementById('db-server-badge');
    if (!badge) return;
    const textEl = document.getElementById('db-server-badge-text');
    const s = data ? data.status : null;
    if (!s) {
        badge.className = 'badge warning';
        if (textEl) textEl.textContent = dbSrvT('monitor.status.unavailable', '不可用');
        // 无快照：重置运行时长基准，停止按旧数据跳秒
        dbUptimeBaseSeconds = 0;
        dbUptimeBaseTs = 0;
        const dbUEl = document.getElementById('db-server-uptime-usage');
        if (dbUEl) dbUEl.textContent = '--';
        badge.title = (data && data.error) ? String(data.error) : '';
        return;
    }
    const pct = dbSrvRatioPercent(s);
    let cls = 'healthy';
    // peer 字段缺失时比率未剔除探针噪声，不作为真实告警依据，徽章强制按 healthy 避免误红
    const badgeEff = dbSrvEffectiveWindow(s);
    const probeUnknown = badgeEff && badgeEff.peerKnown === false;
    if (!probeUnknown) {
        if (pct !== null && pct >= 5) cls = 'error';
        else if (pct !== null && pct >= 1) cls = 'warning';
    }
    badge.className = `badge ${cls}`;

    // 宿主机编译目标 OS·架构（纯 MySQL 协议可得，静态元数据不落库，后端从采集器内存缓存附带）：
    // 形如 "Win64 · x86_64"。host_meta 缺失时回退到 status 旧字段（向后兼容）。
    const meta = data.host_meta || {};
    const osPart = meta.version_compile_os || s.version_compile_os || '';
    const machPart = meta.version_compile_machine || s.version_compile_machine || '';
    const hostInfo = [osPart, machPart].filter(Boolean).join(' · ');
    if (textEl) textEl.textContent = hostInfo || (s.db_version || 'MySQL');

    // MySQL 实例运行时长：校准基准（真正的每秒跳秒由 renderUptime 的 1s ticker 接管）
    // 这样后端 10s 轮询返回一次基准，中间 9s 前端本地累加，秒数平滑增长不跳变
    if (s.uptime_seconds != null) {
        dbUptimeBaseSeconds = s.uptime_seconds;
        dbUptimeBaseTs = Date.now();
        // 立即渲染一次（不等下一秒 tick），避免首次加载时徽章短暂显示 --
        const dbUEl = document.getElementById('db-server-uptime-usage');
        if (dbUEl) dbUEl.textContent = formatUptime(dbUptimeBaseSeconds, true);
    } else {
        // 后端无数据：重置基准，停止按旧数据跳秒
        dbUptimeBaseSeconds = 0;
        dbUptimeBaseTs = 0;
        const dbUEl = document.getElementById('db-server-uptime-usage');
        if (dbUEl) dbUEl.textContent = '--';
    }
    badge.title = [
        // 版本号移入 tooltip（徽章空间有限）；不在 tooltip 展示实例 host:port（内网连接坐标不外泄）
        s.db_version ? `MySQL ${s.db_version}` : '',
        `${dbSrvT('monitor.metric.abort_ratio', '窗口中止连接率')}: ${pct === null
            ? dbSrvT('monitor.status.insufficient_sample_hint_with_conn', '样本不足（窗口新建 {n} / 阈值 20）').replace('{n}', dbSrvNum((dbSrvEffectiveWindow(s) || {}).conn ?? s.connections_delta))
            : pct.toFixed(2) + '%'}`,
        `${dbSrvT('monitor.digest.tab_recent', '近24h告警候选')}: ${data.recent_slow_count || 0}`,
        s.managed_schemas ? `managed: ${s.managed_schemas}` : ''
    ].filter(Boolean).join('\n');
}

// 概览页账套状态卡头部的唯一徽章：融合账套探测健康（/database）与 MySQL 服务端指标，点击跳转数据库页
function updateDbServerMiniBadge(data) {
    const el = document.getElementById('db-server-mini-badge');
    if (!el) return;
    const s = data ? data.status : null;
    const health = _dbOverviewHealth || { ready: false, unhealthy: 0, total: 0 };
    const healthyText = dbSrvT('monitor.metric.healthy', '运行中');
    const unhealthyText = dbSrvT('monitor.metric.unhealthy', '异常');
    const checkingText = dbSrvT('monitor.status.checking', '检查中');

    // 两份数据都未就绪：保持中性“检查中”徽章
    if (!s && !health.ready) {
        el.className = 'badge';
        el.textContent = checkingText;
        el.style.display = 'inline-block';
        el.title = '';
        return;
    }

    // 级别 0=healthy / 1=warning / 2=error，账套探测与 MySQL 指标取更严重者
    const levelOf = (cls) => (cls === 'error' ? 2 : (cls === 'warning' ? 1 : 0));
    let level = 0;
    let mainText = '';
    let pct = null;

    if (s) {
        pct = dbSrvRatioPercent(s);
        let srvCls = 'healthy';
        if (pct !== null) {
            mainText = `MySQL ${pct.toFixed(2)}%`;
            // peer 字段缺失时比率未剔除探针噪声，不作为真实告警依据，不升级告警级别
            const miniEff = dbSrvEffectiveWindow(s);
            const probeUnknown = miniEff && miniEff.peerKnown === false;
            if (!probeUnknown) {
                if (pct >= 5) srvCls = 'error';
                else if (pct >= 1) srvCls = 'warning';
            }
        } else {
            mainText = `MySQL ${dbSrvNum(s.threads_running)}/${dbSrvNum(s.threads_connected)}`;
        }
        if ((data.recent_slow_count || 0) > 0 && srvCls === 'healthy') srvCls = 'warning';
        level = Math.max(level, levelOf(srvCls));
    }

    const dbAbnormal = health.ready && health.unhealthy > 0;
    if (dbAbnormal) level = Math.max(level, 1);

    // 账套状态短文本：无服务端数据时作为主文本，账套异常时作为 MySQL 摘要后的追加标记
    let dbStatusText = healthyText;
    if (health.ready) {
        if (health.total > 0) {
            dbStatusText = dbAbnormal
                ? `${unhealthyText} ${health.unhealthy}/${health.total}`
                : `${healthyText} ${health.total}/${health.total}`;
        } else {
            dbStatusText = dbAbnormal ? unhealthyText : healthyText;
        }
    }

    if (!s) {
        mainText = health.ready ? dbStatusText : checkingText;
    } else if (dbAbnormal) {
        mainText += ` · ${dbStatusText}`;
    }

    const cls = level === 2 ? 'error' : (level === 1 ? 'warning' : 'healthy');
    el.className = `badge ${cls}`;
    el.textContent = mainText;
    el.style.display = 'inline-block';

    const tipLines = [];
    if (health.ready) {
        tipLines.push(`${dbSrvT('monitor.card.db_status', '账套状态')}: ${dbStatusText}`);
    }
    if (s) {
        // tooltip 不展示实例 host:port（内网连接坐标不应随悬停/截图外泄）；仅保留非敏感的版本号
        if (s.db_version) tipLines.push(`MySQL ${s.db_version}`);
        tipLines.push(`${dbSrvT('monitor.metric.abort_ratio', '窗口中止连接率')}: ${pct === null
            ? dbSrvT('monitor.status.insufficient_sample_hint_with_conn', '样本不足（窗口新建 {n} / 阈值 20）').replace('{n}', dbSrvNum((dbSrvEffectiveWindow(s) || {}).conn ?? s.connections_delta))
            : pct.toFixed(2) + '%'}`);
        tipLines.push(`${dbSrvT('monitor.digest.tab_recent', '近24h告警候选')}: ${data.recent_slow_count || 0}`);
    }
    tipLines.push(dbSrvT('monitor.mini.click_hint', '点击查看数据库页'));
    el.title = tipLines.filter(Boolean).join('\n');
}

function switchDigestTab(tab) {
    _digestTab = tab === 'all' ? 'all' : 'recent';
    ['recent', 'all'].forEach((name) => {
        const btn = document.getElementById(`digest-tab-${name}`);
        if (btn) btn.classList.toggle('active', _digestTab === name);
    });
    renderDigestTable();
}

// digest 双榜渲染：recent=后端过滤的近 24h 告警候选；all=最近一轮完整 Top 榜
function renderDigestTable() {
    const tbody = document.getElementById('db-digest-tbody');
    const empty = document.getElementById('db-digest-empty');
    if (!tbody) return;

    const countEl = document.getElementById('digest-recent-count');
    if (countEl) countEl.textContent = _dbServerLatest ? String(_dbServerLatest.recent_slow_count || 0) : '0';

    const rows = !_dbServerLatest ? [] : (_digestTab === 'recent'
        ? (_dbServerLatest.recent_slow || [])
        : (_dbServerLatest.digests || []));

    tbody.innerHTML = '';
    if (!rows.length) {
        if (empty) {
            empty.style.display = 'block';
            empty.textContent = _digestTab === 'recent'
                ? dbSrvT('monitor.digest.empty_recent', '近24h无满足条件（平均耗时≥1s 且 调用≥5次）的慢 SQL 模板')
                : dbSrvT('monitor.digest.empty', '当前榜单暂无记录');
        }
        return;
    }
    if (empty) empty.style.display = 'none';

    rows.forEach((d) => {
        const tr = document.createElement('tr');
        tr.className = 'digest-row';

        const managed = d.managed === true || d.managed === 1;
        let schemaCell = '--';
        if (d.schema_name) {
            const schema = escapeHtml(String(d.schema_name));
            schemaCell = managed
                ? `<span class="digest-schema-tag">${schema}</span>`
                : `<span class="digest-schema-external" title="${escapeHtml(dbSrvT('monitor.digest.external_schema', '非本应用纳管账套'))}">${schema}</span>`;
        }

        const avg = Number(d.avg_timer_ms);
        const max = Number(d.max_timer_ms);
        const calls = Number(d.count_star);
        const noIndex = Number(d.no_index_used);
        // 全部执行都没走索引且有一定调用量才标红，避免累计计数导致满表飘红
        const noIndexWarn = Number.isFinite(noIndex) && noIndex > 0 && Number.isFinite(calls) && calls >= 5 && noIndex >= calls;

        tr.innerHTML =
            `<td>${schemaCell}</td>` +
            `<td><div class="digest-sql-cell" title="${escapeHtml(dbSrvT('monitor.digest.click_expand', '点击展开/收起完整 SQL 模板'))}">${escapeHtml(String(d.digest_text || d.digest || ''))}</div></td>` +
            `<td class="digest-num">${dbSrvNum(d.count_star)}</td>` +
            `<td class="digest-num ${Number.isFinite(avg) && avg >= 1000 ? 'digest-num-warn' : ''}">${dbSrvFormatMs(d.avg_timer_ms)}</td>` +
            `<td class="digest-num ${Number.isFinite(max) && max >= 5000 ? 'digest-num-warn' : ''}">${dbSrvFormatMs(d.max_timer_ms)}</td>` +
            `<td class="digest-age">${dbSrvFormatAge(d.last_seen_age_hours)}</td>` +
            `<td class="digest-num">${dbSrvNum(d.rows_examined)}</td>` +
            `<td class="digest-num">${dbSrvNum(d.rows_sent)}</td>` +
            `<td class="digest-num ${noIndexWarn ? 'digest-num-warn' : ''}">${dbSrvNum(d.no_index_used)}</td>`;

        const detailTr = document.createElement('tr');
        detailTr.className = 'digest-detail-row';
        detailTr.style.display = 'none';
        const detailTd = document.createElement('td');
        detailTd.colSpan = 9;
        const pre = document.createElement('pre');
        pre.className = 'digest-detail-sql';
        pre.textContent = String(d.digest_text || d.digest || '');
        detailTd.appendChild(pre);
        detailTr.appendChild(detailTd);

        // 点击行展开/收起完整模板（事件直接绑定，随重渲染回收）
        tr.style.cursor = 'pointer';
        tr.addEventListener('click', () => {
            const willOpen = detailTr.style.display === 'none';
            detailTr.style.display = willOpen ? 'table-row' : 'none';
            tr.classList.toggle('digest-row-open', willOpen);
        });

        tbody.appendChild(tr);
        tbody.appendChild(detailTr);
    });
}

// 撞库扫描源 IP 榜渲染：host_cache 按来源 IP 聚合的认证失败，Δ 为与上一轮采集的差分
function renderBruteforceTable() {
    const tbody = document.getElementById('db-bruteforce-tbody');
    const empty = document.getElementById('db-bruteforce-empty');
    if (!tbody) return;

    const rows = !_dbServerLatest ? [] : (_dbServerLatest.bruteforce_sources || []);
    const countEl = document.getElementById('bruteforce-count-badge');
    if (countEl) countEl.textContent = String(rows.length);

    tbody.innerHTML = '';
    if (!rows.length) {
        if (empty) {
            empty.style.display = 'block';
            empty.textContent = dbSrvT('monitor.bruteforce.empty', '无认证失败记录（未观测到撞库扫描）');
        }
        return;
    }
    if (empty) empty.style.display = 'none';

    rows.forEach((d) => {
        const tr = document.createElement('tr');
        tr.className = 'digest-row';

        // null/undefined（新进入榜单，无上一轮基线）归一为 NaN，避免 Number(null)===0 与真实增量 0 混淆
        const rawDelta = d.auth_errors_delta;
        const delta = (rawDelta === null || rawDelta === undefined) ? NaN : Number(rawDelta);
        // 窗口内有新增认证失败（Δ>0）标红提示仍在活跃撞库；累计高但 Δ 无增长保持中性；
        // Δ 缺失（新进入榜单）显示 — 并以 title 说明
        const active = Number.isFinite(delta) && delta > 0;
        const deltaText = Number.isFinite(delta)
            ? String(delta)
            : `<span title="${escapeHtml(dbSrvT('monitor.bruteforce.new_source_hint', '新进入榜单的来源，暂无上轮基线'))}">—</span>`;

        tr.innerHTML =
            `<td class="digest-sql-cell" style="font-family:monospace;">${escapeHtml(String(d.host || '--'))}</td>` +
            `<td class="digest-num ${active ? 'digest-num-warn' : ''}">${deltaText}</td>` +
            `<td class="digest-num">${dbSrvNum(d.auth_errors)}</td>` +
            `<td class="digest-num">${dbSrvNum(d.handshake_errors)}</td>` +
            `<td class="digest-age">${escapeHtml(dbSrvMdhm(d.first_seen))}</td>` +
            `<td class="digest-age">${dbSrvFormatAge(d.last_seen_age_hours)}</td>`;

        tbody.appendChild(tr);
    });
}

async function fetchDbServerLatest() {
    try {
        const resp = await fetch(DB_SERVER_LATEST_URL);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        _dbServerLatest = await resp.json();
        updateDbServerCards(_dbServerLatest);
        updateDbServerMiniBadge(_dbServerLatest);
        renderDigestTable();
        renderBruteforceTable();
    } catch (error) {
        // 瞬时失败保留上一轮数据，避免页面闪烁成空态
        console.error('获取 MySQL 服务端指标失败:', error);
    }
}

async function fetchDbServerHistory() {
    try {
        const resp = await fetch(`${DB_SERVER_HISTORY_BASE}?hours=${encodeURIComponent(_dbServerHistoryHours)}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        _dbServerHistory = Array.isArray(data.history) ? data.history : [];
        renderDbServerTrend();
    } catch (error) {
        console.error('获取 MySQL 服务端指标历史失败:', error);
    }
}

// 切到数据库页时调用：立即拉取最新快照与趋势
function refreshDbServerOnPage() {
    initDbServerTrendChart();
    fetchDbServerLatest();
    fetchDbServerHistory();
}

function initDbServerMetricsUI() {
    // 数据到达前先用当前语言渲染中性“检查中”徽章，避免静态中文残留
    updateDbServerMiniBadge(null);
    // Redis 头部徽章同理：数据到达前按当前语言渲染“检查中”
    updateRedisBadge();
    initDbServerTrendChart();
    fetchDbServerLatest();
    setTimeout(fetchDbServerHistory, 300);

    // 实例指标后端 60s 采样一次，前端 60s 轮询即可；趋势仅在停留数据库页时跟随刷新
    if (!_dbServerTimerStarted) {
        _dbServerTimerStarted = true;
        setInterval(() => {
            fetchDbServerLatest();
            if (typeof currentPage !== 'undefined' && currentPage === 'database') {
                fetchDbServerHistory();
            }
        }, DB_SERVER_REFRESH_MS);
    }

    const hoursSelect = document.getElementById('db-server-hours');
    if (hoursSelect) {
        hoursSelect.addEventListener('change', () => {
            _dbServerHistoryHours = Number(hoursSelect.value) || 1;
            fetchDbServerHistory();
        });
    }

    const refreshBtn = document.getElementById('db-server-refresh-btn');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', () => {
            fetchDbServerLatest();
            fetchDbServerHistory();
        });
    }

    const miniBadge = document.getElementById('db-server-mini-badge');
    if (miniBadge) {
        miniBadge.addEventListener('click', () => {
            if (typeof switchPage === 'function') switchPage('database');
        });
    }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initDbServerMetricsUI);
} else {
    initDbServerMetricsUI();
}

