// Settings page: a boundary's time can't be edited while that boundary follows the sun.
// The page works without this script; both times then stay editable.
(function () {
  "use strict";
  var pairs = [];
  document.querySelectorAll("fieldset.group").forEach(function (group) {
    var source = group.querySelector("select[data-source]");
    var time = group.querySelector("input[data-time]");
    if (source && time) pairs.push({ source: source, time: time, keepOpen: !!time.closest(".invalid") });
  });

  // keepOpen: a time the server rejected stays editable until its source is changed.
  function apply(pair) {
    pair.time.disabled = pair.source.value !== "fixed" && !pair.keepOpen;
  }

  pairs.forEach(function (pair) {
    apply(pair);
    pair.source.addEventListener("change", function () {
      pair.keepOpen = false;
      apply(pair);
    });
    // A disabled input isn't submitted, and its value is still the fallback time: send it.
    pair.time.form.addEventListener("submit", function () {
      pair.time.disabled = false;
    });
  });
  // Coming back through the back/forward cache, after a submit enabled everything.
  window.addEventListener("pageshow", function () {
    pairs.forEach(apply);
  });
})();
