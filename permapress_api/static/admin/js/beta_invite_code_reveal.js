(function () {
  function bindToggle(button) {
    button.addEventListener("click", function () {
      var wrap = button.closest(".beta-invite-code-wrap");
      if (!wrap) return;
      var input = wrap.querySelector(".beta-invite-code-input");
      if (!input) return;
      var showing = input.type === "text";
      input.type = showing ? "password" : "text";
      button.textContent = showing ? "Show" : "Hide";
    });
  }

  function init() {
    document.querySelectorAll(".beta-invite-code-toggle").forEach(bindToggle);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
