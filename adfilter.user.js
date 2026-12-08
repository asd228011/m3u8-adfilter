// ==UserScript==
// @name         m3u8 去广告（adfilter）
// @namespace    m3u8-adfilter
// @version      1.0.0
// @description  把页面里的 m3u8 请求转到本地去广告代理，自动剔除插播广告
// @match        *://*/*
// @run-at       document-start
// @grant        none
// ==/UserScript==

(function () {
  'use strict';

  // 由服务端自动填成 http://<你的IP>:18089/api/hls?u=
  var PROXY = '__PROXY__';

  function isM3u8(u) {
    return u && /\.m3u8(\?|$)/i.test(u) && u.indexOf(PROXY) !== 0;
  }

  var of = window.fetch;
  if (of) {
    window.fetch = function (input, init) {
      try {
        var url = (typeof input === 'string') ? input : (input && input.url);
        if (isM3u8(url)) {
          var nu = PROXY + encodeURIComponent(url);
          if (typeof input === 'string') input = nu;
          else input = new Request(nu, input);
        }
      } catch (e) {}
      return of.call(this, input, init);
    };
  }

  var oo = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (m, u) {
    try {
      if (isM3u8(String(u))) u = PROXY + encodeURIComponent(String(u));
    } catch (e) {}
    return oo.apply(this, arguments.length > 2
      ? [m, u].concat(Array.prototype.slice.call(arguments, 2))
      : [m, u]);
  };
})();
