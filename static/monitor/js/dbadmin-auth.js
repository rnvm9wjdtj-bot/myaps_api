/**
 * dbadmin-auth.js — db-admin 独立鉴权共享模块（index.html / db-admin.html 共用）
 *
 * 账号源：peg_main.t_user（后端 /monitor/api/db-admin/auth/login 校验）
 * 登录态：token 存 localStorage（key: dbadmin_token），TTL 15 天（由后端 session 控制）
 *
 * 提供：
 *   - DbAdminAuth.getToken() / clearToken() / setToken(token, user)
 *   - DbAdminAuth.fetch(url, options)   自动带 X-DbAdmin-Token，401 清 token 并抛 'unauthorized'
 *   - DbAdminAuth.login(username, password)  调后端登录，成功存 token
 *   - DbAdminAuth.showLogin() / hideLogin()  显示/隐藏登录遮罩（页面需提供 #auth-overlay）
 *
 * 页面需自行提供：
 *   - #auth-overlay 登录遮罩容器（display:none 默认）
 *   - #auth-username 用户名输入框
 *   - #auth-password 密码输入框
 *   - #auth-error 错误提示 div
 *   - onclick 调用 DbAdminAuth.doLogin()
 */
(function (global) {
    'use strict';

    var TOKEN_KEY = 'dbadmin_token';
    var USER_KEY = 'dbadmin_user';

    function getToken() {
        return localStorage.getItem(TOKEN_KEY) || '';
    }

    function getUser() {
        return localStorage.getItem(USER_KEY) || '';
    }

    function setToken(token, user, expiresAt) {
        localStorage.setItem(TOKEN_KEY, token);
        if (user) localStorage.setItem(USER_KEY, user);
        if (expiresAt) localStorage.setItem('dbadmin_expires_at', String(expiresAt));
    }

    function getExpiresAt() {
        return parseFloat(localStorage.getItem('dbadmin_expires_at') || '0');
    }

    function clearToken() {
        localStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem(USER_KEY);
        localStorage.removeItem('dbadmin_expires_at');
    }

    // 原生 fetch 引用（避免与上面的包装冲突）
    var rawFetch = window.fetch.bind(window);

    // 带鉴权的 fetch：自动注入 X-DbAdmin-Token，401 清 token 并抛 'unauthorized'
    // 无 token 时自动弹登录遮罩（懒鉴权），并抛 'unauthorized' 让调用方停止
    async function fetch(url, options) {
        options = options || {};
        var token = getToken();
        if (!token) {
            showLogin();   // 懒鉴权：弹遮罩让用户登录
            var err = new Error('unauthorized');
            err.code = 'unauthorized';
            throw err;
        }
        options.headers = Object.assign({}, options.headers || {}, { 'X-DbAdmin-Token': token });
        var resp = await rawFetch(url, options);
        if (resp.status === 401) {
            clearToken();
            showLogin();   // token 过期/无效：弹遮罩重新登录
            var err2 = new Error('unauthorized');
            err2.code = 'unauthorized';
            throw err2;
        }
        return resp;
    }

    // 调后端登录
    async function login(username, password) {
        try {
            var resp = await rawFetch('/monitor/api/db-admin/auth/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username: username, password: password }),
            });
            var data = await resp.json();
            if (resp.ok && data.success) {
                setToken(data.token, data.user, data.expires_at);
                return { success: true, token: data.token, user: data.user, expires_at: data.expires_at };
            }
            return { success: false, error: data.detail || '登录失败' };
        } catch (e) {
            return { success: false, error: '网络错误：' + e.message };
        }
    }

    // 显示/隐藏登录遮罩（同时管理 body.logging-in 隐藏主内容，冷启动与运行期 401 口径一致，避免透底）
    // 页面 CSS 需提供 body.logging-in .container { display:none }（db-admin.html / index.html 已内置）
    function showLogin() {
        document.body.classList.add('logging-in');
        var ov = document.getElementById('auth-overlay');
        if (ov) ov.style.display = 'flex';
    }

    function hideLogin() {
        document.body.classList.remove('logging-in');
        var ov = document.getElementById('auth-overlay');
        if (ov) ov.style.display = 'none';
    }

    // 默认 doLogin（页面可直接 onclick="DbAdminAuth.doLogin()"）
    async function doLogin(onSuccess) {
        var usernameEl = document.getElementById('auth-username');
        var passwordEl = document.getElementById('auth-password');
        var errorEl = document.getElementById('auth-error');
        if (!usernameEl || !passwordEl) return;

        var username = usernameEl.value.trim();
        var password = passwordEl.value;
        if (errorEl) errorEl.textContent = '';

        if (!username || !password) {
            if (errorEl) errorEl.textContent = '请输入用户名和密码';
            return;
        }
        var r = await login(username, password);
        if (r.success) {
            passwordEl.value = '';
            hideLogin();
            if (typeof onSuccess === 'function') onSuccess(r.user);
        } else {
            if (errorEl) errorEl.textContent = r.error;
        }
    }

    global.DbAdminAuth = {
        getToken: getToken,
        getUser: getUser,
        getExpiresAt: getExpiresAt,
        setToken: setToken,
        clearToken: clearToken,
        fetch: fetch,
        login: login,
        showLogin: showLogin,
        hideLogin: hideLogin,
        doLogin: doLogin
    };
})(window);
