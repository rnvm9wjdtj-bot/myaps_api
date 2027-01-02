/**
 * mds-fetch-bridge.js — MDS 页面（index 与模块页共用）全局 fetch 桥
 *
 * 职责：
 *   1. 对 /api/mds 请求自动注入 X-DbAdmin-Token（页面登录态）；
 *   2. 数据库迁移执行类路径（check-permission/diff/execute）改挂一次性 OM 凭证
 *      X-Om-Token（不落 storage，仅存本模块内存变量；页面刷新即失，需重新输入口令）；
 *      drift-status/versions 属只读提示通道，仍走 db-admin token。
 *   3. /api/mds 请求收到 401：清 db-admin token；模块页（redirectOnUnauthorized）
 *      跳回 /mds 登录，首页弹登录遮罩。
 *
 * 依赖：dbadmin-auth.js、om-auth.js 先于本脚本加载（om-auth 需捕获未包装的原生 fetch）。
 * 用法：MdsFetchBridge.install({ redirectOnUnauthorized: true })  // 模块页传 true
 */
var MdsFetchBridge = (function () {
    var _origFetch = window.fetch.bind(window);
    // OM 一次性凭证：只存内存，不落 localStorage/sessionStorage
    var _omToken = '';

    // 迁移执行类路径：后端 _mds_auth_dependency 只认 OM token（双钥匙分区）
    function _isOmMigratePath(url) {
        var path = url.split('?')[0];
        return path.indexOf('/api/mds/migrate/') === 0 &&
            !/^\/api\/mds\/migrate\/(drift-status|versions)$/.test(path);
    }

    function setOmToken(t) { _omToken = t || ''; }
    function getOmToken() { return _omToken; }
    function clearOmToken() { _omToken = ''; }

    // 供业务层发起需要 OM 的一次性登录：口令换成短时 OM token 存内存
    async function omLogin(password) {
        var r = await OmAuth.login(password);
        if (r.success) {
            _omToken = r.token;
            // 不落 OmAuth 的 sessionStorage（MDS 场景要求一次性、不存 OM token）
            OmAuth.clearToken();
        }
        return r;
    }

    function install(opts) {
        opts = opts || {};
        window.fetch = function (input, init) {
            init = init || {};
            var url = (typeof input === 'string') ? input : (input && input.url) || '';
            var isMds = url.indexOf('/api/mds') !== -1;
            var omPath = _isOmMigratePath(url);
            if (isMds) {
                var h = new Headers((init && init.headers) || (typeof input !== 'string' && input.headers) || {});
                var t = DbAdminAuth.getToken();
                if (t) h.set('X-DbAdmin-Token', t);
                if (omPath && _omToken) h.set('X-Om-Token', _omToken);
                init.headers = h;
            }
            return _origFetch(input, init).then(function (resp) {
                if (isMds && resp.status === 401) {
                    if (omPath) clearOmToken();  // OM 过期/失效：一次性凭证作废
                    if (!omPath) {
                        // db-admin 态失效：清 token 并回登录态
                        DbAdminAuth.clearToken();
                        if (opts.redirectOnUnauthorized) {
                            location.href = '/mds';
                        } else {
                            DbAdminAuth.showLogin();
                        }
                    }
                    var err = new Error(omPath ? 'om_unauthorized' : 'unauthorized');
                    err.code = omPath ? 'om_unauthorized' : 'unauthorized';
                    throw err;
                }
                return resp;
            });
        };
    }

    return {
        install: install,
        omLogin: omLogin,
        getOmToken: getOmToken,
        setOmToken: setOmToken,
        clearOmToken: clearOmToken
    };
})();
