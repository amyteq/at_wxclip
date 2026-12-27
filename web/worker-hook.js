/* wx-dlh worker hook - the local proxy puts this in front of WeChat's decrypt worker.
 *
 * On some desktop clients the Channels page is a package inside WeChat (a "liteapp"), so
 * no HTML passes the proxy and web/inject.js has nowhere to go. That page still loads its
 * decrypt worker from the CDN and hands it each clip's address and key in a CUT message.
 *
 * It is prepended to someone else's script, so it must never throw, stays ASCII, and
 * listens with addEventListener: the worker assigns self.onmessage for itself. A worker
 * runs from a blob: address, which is why the capture URL is absolute. ES5, as inject.js.
 */
(function () {
  "use strict";

  var seen = {};
  var skips = {
    unencrypted: { count: 0, next: 1 },
    invalid_seed: { count: 0, next: 1 }
  };

  function post(payload) {
    fetch("https://res.wx.qq.com__WX_DLH_CAPTURE_PATH__", {
      method: "POST",
      body: JSON.stringify(payload),
      headers: { "Content-Type": "text/plain;charset=UTF-8" },
      credentials: "omit"
    })["catch"](function () {});
  }

  function send(kind, payload) {
    payload.kind = kind;
    payload.page_url = "worker:" + self.location.protocol;
    payload.user_agent = navigator.userAgent;
    payload.wx_dlh_version = "__WX_DLH_VERSION__";
    post(payload);
  }

  function skip(reason) {
    var counter = skips[reason];
    counter.count++;
    if (counter.count === counter.next) {
      counter.next *= 2;
      post({ kind: "worker_skip", reason: reason, count: counter.count });
    }
  }

  function onMessage(event) {
    var cut = event.data;
    if (!cut || cut.cmd !== "CUT") {
      return;
    }
    // disableDecrypt means the file is not encrypted: there is no key to report.
    if (cut.disableDecrypt) {
      skip("unencrypted");
      return;
    }
    if (typeof cut.url !== "string") {
      return;
    }
    // A seed that is not a digit string is either "undefined" or already lost precision.
    if (typeof cut.seed !== "string" || !/^[0-9]{1,20}$/.test(cut.seed)) {
      skip("invalid_seed");
      return;
    }
    // CUT repeats on every seek, and what follows the bare address can change each time.
    var at = cut.url.indexOf("&token=");
    var url = at < 0 ? cut.url : cut.url.slice(0, at);
    if (!url || seen[url]) {
      return;
    }
    seen[url] = true;
    send("capture", {
      api: "decrypt-worker:CUT",
      err_msg: "",
      media: [
        {
          url: url,
          url_token: cut.url.slice(url.length),
          decode_key: cut.seed,
          decode_key_json_type: "string",
          file_size: typeof cut.contentLen === "number" ? cut.contentLen : null,
          description: "",
          nickname: ""
        }
      ]
    });
  }

  try {
    self.addEventListener("message", function (event) {
      try {
        onMessage(event);
      } catch (e) {
        /* playback matters more than this capture */
      }
    });
    send("probe", { worker: true });
  } catch (e) {
    /* same: the worker script below still has to run */
  }
})();
