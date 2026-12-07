/*!
 * 澳门大学研究生招生问答 · 官网嵌入挂件
 * 用法（官网管理员在 </body> 前加一行）：
 *   <script src="https://qa.example.edu.mo/static/widget.js" defer></script>
 * 可选属性：data-color="#0b3d7a"  data-label="申请问答"  data-position="right|left"
 * 采用 iframe 隔离，不影响官网原有样式与脚本。
 */
(function () {
  if (window.__UMQA_LOADED__) return;
  window.__UMQA_LOADED__ = true;

  var script = document.currentScript || document.querySelector('script[src*="widget.js"]');
  var base = (script && script.src) ? script.src.replace(/\/static\/widget\.js.*$/, "") : "";
  var color = (script && script.dataset.color) || "#0b3d7a";
  var label = (script && script.dataset.label) || "申请问答";
  var side = (script && script.dataset.position) === "left" ? "left" : "right";

  var css = [
    ".umqa-btn{position:fixed;bottom:24px;" + side + ":24px;z-index:2147483000;display:flex;align-items:center;gap:6px;",
    "background:" + color + ";color:#fff;border:none;border-radius:28px;padding:12px 18px;font-size:15px;cursor:pointer;",
    "box-shadow:0 6px 20px rgba(0,0,0,.2);font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif}",
    ".umqa-btn:hover{filter:brightness(1.1)}",
    ".umqa-panel{position:fixed;bottom:88px;" + side + ":24px;z-index:2147483001;width:380px;height:600px;max-height:calc(100vh - 110px);",
    "border-radius:14px;overflow:hidden;box-shadow:0 12px 40px rgba(0,0,0,.25);background:#fff;display:none}",
    ".umqa-panel.open{display:block}",
    ".umqa-panel iframe{width:100%;height:100%;border:0}",
    "@media (max-width:600px){.umqa-panel{left:0;right:0;bottom:0;width:100%;height:100%;max-height:100%;border-radius:0}}"
  ].join("");
  var style = document.createElement("style");
  style.textContent = css;
  document.head.appendChild(style);

  var btn = document.createElement("button");
  btn.className = "umqa-btn";
  btn.type = "button";
  btn.setAttribute("aria-label", label);
  btn.innerHTML = '<span style="font-size:18px">💬</span><span></span>';
  btn.lastChild.textContent = label;

  var panel = document.createElement("div");
  panel.className = "umqa-panel";
  var loaded = false;

  function toggle(open) {
    var willOpen = typeof open === "boolean" ? open : !panel.classList.contains("open");
    if (willOpen && !loaded) {  // 懒加载：用户点击后才加载 iframe，不拖慢官网
      var iframe = document.createElement("iframe");
      iframe.src = base + "/chat?embed=1&channel=widget";
      iframe.title = label;
      panel.appendChild(iframe);
      loaded = true;
    }
    panel.classList.toggle("open", willOpen);
    btn.lastChild.textContent = willOpen ? "收起" : label;
  }

  btn.addEventListener("click", function () { toggle(); });
  window.addEventListener("message", function (e) {
    if (e.data === "umqa:close" && base.indexOf(e.origin) === 0) toggle(false);
  });

  function mount() { document.body.appendChild(panel); document.body.appendChild(btn); }
  if (document.body) mount(); else document.addEventListener("DOMContentLoaded", mount);
})();
