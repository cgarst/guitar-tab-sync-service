// Added by the desktop shell to every page in its window: text cannot be highlighted outside the form fields, and the
// page cannot be zoomed by pinching. The same pages in a browser are left as they are.
(function () {
  var css = '*{-webkit-user-select:none!important;user-select:none!important;-webkit-touch-callout:none}' +
    'input,textarea{-webkit-user-select:text!important;user-select:text!important}' +
    'html{touch-action:pan-x pan-y}';
  function style() {
    var s = document.createElement('style');
    s.textContent = css;
    (document.head || document.documentElement).appendChild(s);
  }
  if (document.head) style();
  else document.addEventListener('DOMContentLoaded', style);
  function stop(e) { e.preventDefault(); }
  // A pinch arrives as gesture events in WebKit (macOS) and as a wheel turned with Ctrl in WebView2 (Windows).
  ['gesturestart', 'gesturechange', 'gestureend'].forEach(function (type) {
    window.addEventListener(type, stop, { capture: true, passive: false });
  });
  window.addEventListener('wheel', function (e) { if (e.ctrlKey) e.preventDefault(); }, { capture: true, passive: false });
})();
