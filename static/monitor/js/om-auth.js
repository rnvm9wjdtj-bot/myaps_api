/**
 * om-auth.js — 轻量运维鉴权共享模块（monitor.js / om.html 共用）
 *
 * 提供：
 *   - OmAuth.getToken() / OmAuth.clearToken()   sessionStorage 读写（key 与 om.html 一致：om_token / om_expires）
 *   - OmAuth.login(password)                    challenge → HMAC-SHA256(password, nonce) → login → 存 token
 *   - OmAuth.fetchWithAuth(url, options)        自动带 X-Om-Token，401 时清 token 并抛 'unauthorized'
 *   - OmAuth.hmacSha256Hex(key, msg)            纯 JS HMAC-SHA256（十六进制），与后端 routers.py 对齐
 *
 * 说明：
 *   - token 存 sessionStorage，om.html 与 monitor/index.html 同 origin 互通，登录一次两页共享。
 *   - 本模块不依赖任何 UI 元素（不操作 auth-overlay），UI 层由各页面自行实现。
 */
(function (global) {
    'use strict';

    var TOKEN_KEY = 'om_token';
    var EXPIRES_KEY = 'om_expires';

    // 原生 fetch 快照：本模块约定在页面全局 fetch 包装（如 MDS mds-fetch-bridge）
    // 安装之前加载，此处捕获的是未包装版本，保证 challenge/login 握手不被包装误伤
    var rawFetch = window.fetch.bind(window);

    // API_BASE 由各页面在引入本脚本前定义（monitor.js / om.html 均已定义）；
    // 未定义的页面（如 MDS）回退到 monitor API 根路径
    function apiBase() {
        return (typeof API_BASE !== 'undefined') ? API_BASE : '/monitor/api';
    }

    // ===== 纯 JS SHA-256 / HMAC-SHA256（从 om.html 复制，经测试兼容 HTTP/非 localhost） =====
    function utf8Encode(str) {
        return Array.from(new TextEncoder().encode(str));
    }

    function rotr(n, s) { return (n >>> s) | (n << (32 - s)); }

    function sha256Bytes(message) {
        // message: number[] (0-255) -> number[] (32 字节)
        var K = [
            0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
            0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
            0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
            0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
            0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
            0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
            0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
            0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
        ];
        var h0 = 0x6a09e667|0, h1 = 0xbb67ae85|0, h2 = 0x3c6ef372|0, h3 = 0xa54ff53a|0;
        var h4 = 0x510e527f|0, h5 = 0x9b05688c|0, h6 = 0x1f83d9ab|0, h7 = 0x5be0cd19|0;

        var msgLen = message.length;
        var padded = message.slice();
        padded.push(0x80);
        while (padded.length % 64 !== 56) padded.push(0);
        var bitLenLow = msgLen * 8;
        padded.push(0, 0, 0, 0);
        padded.push((bitLenLow >>> 24) & 0xff, (bitLenLow >>> 16) & 0xff, (bitLenLow >>> 8) & 0xff, bitLenLow & 0xff);

        for (var offset = 0; offset < padded.length; offset += 64) {
            var w = new Array(64);
            for (var i = 0; i < 16; i++) {
                w[i] = ((padded[offset + i*4] << 24) | (padded[offset + i*4+1] << 16) |
                        (padded[offset + i*4+2] << 8) | padded[offset + i*4+3]) | 0;
            }
            for (var i = 16; i < 64; i++) {
                var w15 = w[i-15], w2 = w[i-2];
                var s0 = rotr(w15, 7) ^ rotr(w15, 18) ^ (w15 >>> 3);
                var s1 = rotr(w2, 17) ^ rotr(w2, 19) ^ (w2 >>> 10);
                w[i] = (w[i-16] + s0 + w[i-7] + s1) | 0;
            }
            var a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
            for (var j = 0; j < 64; j++) {
                var S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
                var ch = (e & f) ^ (~e & g);
                var temp1 = (h + S1 + ch + K[j] + w[j]) | 0;
                var S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
                var maj = (a & b) ^ (a & c) ^ (b & c);
                var temp2 = (S0 + maj) | 0;
                h = g; g = f; f = e; e = (d + temp1) | 0;
                d = c; c = b; b = a; a = (temp1 + temp2) | 0;
            }
            h0 = (h0 + a) | 0; h1 = (h1 + b) | 0; h2 = (h2 + c) | 0; h3 = (h3 + d) | 0;
            h4 = (h4 + e) | 0; h5 = (h5 + f) | 0; h6 = (h6 + g) | 0; h7 = (h7 + h) | 0;
        }
        var result = [];
        var hs = [h0, h1, h2, h3, h4, h5, h6, h7];
        for (var k = 0; k < hs.length; k++) {
            result.push((hs[k] >>> 24) & 0xff, (hs[k] >>> 16) & 0xff, (hs[k] >>> 8) & 0xff, hs[k] & 0xff);
        }
        return result;
    }

    function hmacSha256Hex(key, msg) {
        var keyBytes = utf8Encode(key);
        var msgBytes = utf8Encode(msg);
        var k = keyBytes;
        if (k.length > 64) k = sha256Bytes(k);
        var ipad = new Array(64).fill(0x36);
        var opad = new Array(64).fill(0x5c);
        for (var i = 0; i < 64; i++) {
            ipad[i] = (ipad[i] ^ (k[i] || 0)) & 0xff;
            opad[i] = (opad[i] ^ (k[i] || 0)) & 0xff;
        }
        var inner = sha256Bytes(ipad.concat(msgBytes));
        var outer = sha256Bytes(opad.concat(inner));
        return outer.map(function (b) { return b.toString(16).padStart(2, '0'); }).join('');
    }

    // ===== token 读写 =====
    function getToken() {
        return sessionStorage.getItem(TOKEN_KEY) || '';
    }

    function getExpiresAt() {
        return parseInt(sessionStorage.getItem(EXPIRES_KEY) || '0', 10);
    }

    function clearToken() {
        sessionStorage.removeItem(TOKEN_KEY);
        sessionStorage.removeItem(EXPIRES_KEY);
    }

    function _saveToken(token, expiresAt) {
        sessionStorage.setItem(TOKEN_KEY, token);
        sessionStorage.setItem(EXPIRES_KEY, String(expiresAt));
    }

    // ===== 登录：challenge -> HMAC -> login =====
    // 返回 { success, token?, expires_at?, error? }
    async function login(password) {
        if (!password) {
            return { success: false, error: 'empty_password' };
        }
        try {
            var chResp = await rawFetch(apiBase() + '/om/auth/challenge');
            var chData = await chResp.json();
            if (!chData.success) {
                return { success: false, error: 'auth_not_enabled' };
            }
            var hmac = hmacSha256Hex(password, chData.nonce);
            var loginResp = await rawFetch(apiBase() + '/om/auth/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ nonce: chData.nonce, hmac: hmac }),
            });
            var loginData = await loginResp.json();
            if (!loginData.success) {
                return { success: false, error: loginData.error || 'login_failed' };
            }
            _saveToken(loginData.token, loginData.expires_at);
            return { success: true, token: loginData.token, expires_at: loginData.expires_at };
        } catch (e) {
            return { success: false, error: 'network_error' };
        }
    }

    // ===== 带鉴权的 fetch：自动注入 X-Om-Token，401 清 token 并抛 'unauthorized' =====
    async function fetchWithAuth(url, options) {
        options = options || {};
        var token = getToken();
        if (!token) {
            var err = new Error('unauthorized');
            err.code = 'unauthorized';
            throw err;
        }
        options.headers = Object.assign({}, options.headers || {}, { 'X-Om-Token': token });
        var resp = await fetch(url, options);
        if (resp.status === 401) {
            clearToken();
            var err2 = new Error('unauthorized');
            err2.code = 'unauthorized';
            throw err2;
        }
        return resp;
    }

    global.OmAuth = {
        getToken: getToken,
        getExpiresAt: getExpiresAt,
        clearToken: clearToken,
        login: login,
        fetchWithAuth: fetchWithAuth,
        hmacSha256Hex: hmacSha256Hex
    };
})(window);
