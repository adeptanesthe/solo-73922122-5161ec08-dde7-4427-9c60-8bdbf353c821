/* 挖矿任务前端：纯 JS SHA-256 + nonce 搜索 + 进度保存 + 提交验证。
 *
 * 摘要规则（与服务端 app/core.py 完全一致）：
 *   hex = SHA256(UTF-8("任务号|父块|奖励|份额截止号|nonce"))
 * 有效当且仅当 hex 以 window.MINING_DIFFICULTY（默认 "0000"）开头。
 *
 * 不依赖 crypto.subtle（非安全上下文也能跑），页面自检 sha256("abc") 失败会停用搜索。
 */
(function () {
  "use strict";

  var DIFFICULTY = window.MINING_DIFFICULTY || "0000";
  var encoder = new TextEncoder();

  // ------------------------------------------------------------------ //
  // SHA-256（输入 Uint8Array，输出小写十六进制）
  // ------------------------------------------------------------------ //
  var K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1,
    0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
    0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
    0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147,
    0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
    0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
    0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
    0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
    0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
  ]);

  function rotr(x, n) { return ((x >>> n) | (x << (32 - n))) >>> 0; }

  function sha256Bytes(bytes) {
    var H = new Uint32Array([
      0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
      0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
    ]);
    var len = bytes.length;
    var totalLen = (((len + 8) >> 6) + 1) << 6;
    var msg = new Uint8Array(totalLen);
    msg.set(bytes);
    msg[len] = 0x80;
    var view = new DataView(msg.buffer);
    view.setUint32(totalLen - 8, Math.floor(len / 0x20000000));
    view.setUint32(totalLen - 4, (len << 3) >>> 0);

    var w = new Uint32Array(64);
    var a, b, c, d, e, f, g, h, i, s0, s1, t1, t2;
    for (var block = 0; block < totalLen; block += 64) {
      for (i = 0; i < 16; i++) w[i] = view.getUint32(block + i * 4);
      for (i = 16; i < 64; i++) {
        s0 = (rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3)) >>> 0;
        s1 = (rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10)) >>> 0;
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }
      a = H[0]; b = H[1]; c = H[2]; d = H[3];
      e = H[4]; f = H[5]; g = H[6]; h = H[7];
      for (i = 0; i < 64; i++) {
        s1 = (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) >>> 0;
        t1 = (h + s1 + ((e & f) ^ (~e & g)) + K[i] + w[i]) >>> 0;
        s0 = (rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) >>> 0;
        t2 = (s0 + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
        h = g; g = f; f = e; e = (d + t1) >>> 0;
        d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0;
      H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0;
      H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0;
      H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
    }
    return H;
  }

  function toHex(words) {
    var out = "";
    for (var i = 0; i < words.length; i++) {
      out += ("00000000" + words[i].toString(16)).slice(-8);
    }
    return out;
  }

  function sha256Hex(text) {
    return toHex(sha256Bytes(encoder.encode(text)));
  }

  var SELF_TEST_OK =
    sha256Hex("abc") ===
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";

  // ------------------------------------------------------------------ //
  // 每个未出块任务一张挖矿卡片
  // ------------------------------------------------------------------ //
  function postJSON(url, payload, keepalive) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      keepalive: !!keepalive
    });
  }

  function setupMiner(card) {
    var code = card.dataset.code;
    var taskNo = parseInt(card.dataset.taskNo, 10);
    var prefix = taskNo + "|" + card.dataset.parent + "|" +
                 card.dataset.reward + "|" + card.dataset.cutoff + "|";
    // progress_nonce 语义为“已检到该 nonce（含）”；0 同时表示尚未开始，
    // 此时从 nonce=0 找起（宁可多试一次，不漏掉 nonce 0）。
    var savedProgress = parseInt(card.dataset.progress, 10);
    var nextNonce = savedProgress > 0 ? savedProgress + 1 : 0;

    var startBtn = card.querySelector(".start-btn");
    var pauseBtn = card.querySelector(".pause-btn");
    var stateEl = card.querySelector(".m-state");
    var nonceEl = card.querySelector(".cur-nonce");
    var triedEl = card.querySelector(".tried");
    var rateEl = card.querySelector(".rate");
    var digestEl = card.querySelector(".cur-digest");
    var savedEl = card.querySelector(".saved-progress");
    var resultEl = card.querySelector(".miner-result");

    var running = false;
    var tried = 0;
    var lastCheckpoint = 0;
    var rateWindow = { t: 0, n: 0 };

    function setState(text) { stateEl.textContent = text; }

    function showResult(kind, html) {
      resultEl.innerHTML = '<div class="flash ' + kind + '" style="margin:0">' + html + "</div>";
    }

    function checkpoint(keepalive) {
      var checked = nextNonce - 1;
      if (checked < 0) return;
      lastCheckpoint = Date.now();
      postJSON("/api/scenario/" + code + "/mining/" + taskNo + "/progress",
               { nonce: checked }, keepalive)
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data && typeof data.progress_nonce === "number") {
            savedEl.textContent = data.progress_nonce;
          }
        })
        .catch(function () { /* 网络抖动时下次切片会重试 */ });
    }

    function submitSolution(nonce, digest) {
      setState("已找到，提交验证中");
      showResult("ok", "🎯 找到 nonce=<b>" + nonce + "</b>，摘要 <span class='mono'>" +
                 digest.slice(0, 20) + "…</span>，正在提交服务器登记奖励块…");
      postJSON("/api/scenario/" + code + "/mining/" + taskNo + "/submit",
               { nonce: nonce })
        .then(function (r) {
          return r.json().then(function (data) { return { status: r.status, data: data }; });
        })
        .then(function (res) {
          var data = res.data || {};
          if (res.status === 200 && data.ok) {
            setState("已出块");
            showResult("ok", "✅ " + (data.message || "已登记奖励块") +
                       "<br><span class='small'>页面即将刷新以展示新区块…</span>");
            setTimeout(function () { window.location.reload(); }, 1400);
          } else if (res.status === 409) {
            setState("被拒");
            showResult("warn", "⚠️ " + (data.message || data.error || "提交被拒"));
          } else {
            setState("失败");
            showResult("err", "❌ " + (data.error || data.message ||
                       "提交失败（任务可能已随样例重置而失效）"));
          }
        })
        .catch(function () {
          setState("提交出错");
          showResult("err", "❌ 网络错误，解尚未提交；可点“开始搜索”重试（会从已保存进度继续）。");
        });
    }

    function step() {
      if (!running) return;
      var sliceStart = Date.now();
      var digest = "";
      while (Date.now() - sliceStart < 50) {
        digest = sha256Hex(prefix + nextNonce);
        tried++;
        rateWindow.n++;
        if (digest.slice(0, DIFFICULTY.length) === DIFFICULTY) {
          running = false;
          startBtn.disabled = true;
          pauseBtn.disabled = true;
          nonceEl.textContent = nextNonce;
          digestEl.textContent = digest;
          submitSolution(nextNonce, digest);
          return;
        }
        nextNonce++;
      }
      var now = Date.now();
      if (rateWindow.t === 0) rateWindow.t = now;
      var elapsed = now - rateWindow.t;
      if (elapsed >= 500) {
        rateEl.textContent = Math.round(rateWindow.n * 1000 / elapsed).toLocaleString();
        rateWindow.t = now;
        rateWindow.n = 0;
      }
      nonceEl.textContent = nextNonce.toLocaleString();
      triedEl.textContent = tried.toLocaleString();
      digestEl.textContent = digest;
      if (now - lastCheckpoint >= 5000) checkpoint(false);
      setTimeout(step, 0);
    }

    startBtn.addEventListener("click", function () {
      if (running) return;
      running = true;
      startBtn.disabled = true;
      pauseBtn.disabled = false;
      setState("搜索中");
      lastCheckpoint = Date.now();
      step();
    });

    pauseBtn.addEventListener("click", function () {
      if (!running) return;
      running = false;
      startBtn.disabled = false;
      pauseBtn.disabled = true;
      setState("已暂停（进度已保存）");
      checkpoint(false);
    });

    window.addEventListener("pagehide", function () {
      if (running || tried > 0) checkpoint(true);
    });

    if (!SELF_TEST_OK) {
      startBtn.disabled = true;
      setState("不可用");
      showResult("err", "❌ 浏览器端 SHA-256 自检失败，已停用自动搜索；仍可手动提交 nonce。");
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    var cards = document.querySelectorAll(".miner");
    for (var i = 0; i < cards.length; i++) setupMiner(cards[i]);
  });
})();
