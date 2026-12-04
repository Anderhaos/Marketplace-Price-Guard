/* Geometry-aware pressed state: no form interception, no DOM wrapping,
   no preventDefault, no change to links or business actions. */
(() => {
  "use strict";
  const selector = "button, input[type=button], input[type=submit], input[type=reset], a.button, a.secondary, a[role=button], [role=button]:not(a), a.owner-outline-button, a.owner-primary-button, a.owner-website-link, a.owner-navlink, a.owner-card-link, .econ-tabs a, .site-nav>a, a.nav-primary, a.nav-accent, a.wb-filter-chip, a.summary-cell, a.os-togglelink, a.wb-open-partners, a.seller-marketplace-manage, a.bank, .object-tools a, .submit-row a.deletelink, a.cancel-link, .nosale-native-nav a, .marketplace-picker>summary, .seller-more-menu>summary";
  const props = ["--nosale-press-top", "--nosale-press-bottom", "--nosale-press-height", "--nosale-press-width"];
  let pressed = null;
  let pointer = null;
  let keyboard = null;

  function release() {
    if (pressed) {
      pressed.classList.remove("nosale-pressed", "nosale-press-fixed");
      for (const prop of props) pressed.style.removeProperty(prop);
    }
    pressed = null;
    pointer = null;
    keyboard = null;
  }

  function begin(target) {
    const element = target instanceof Element ? target.closest(selector) : null;
    if (!element || element.matches(":disabled,[aria-disabled=true],.is-submitting")) return false;
    release();
    const computed = getComputedStyle(element);
    const top = parseFloat(computed.paddingTop) || 0;
    const bottom = parseFloat(computed.paddingBottom) || 0;
    const shift = Math.min(2, bottom);
    const center = /flex|grid/.test(computed.display) || element.matches("button,input");
    // Balanced padding shifts a centered or normal text label by 2px
    // without resizing. For zero-padding icon controls, keep the exact
    // border box and compensate the unused lower padding.
    const extra = center ? 4 - shift : 2;
    element.style.setProperty("--nosale-press-top", (top + extra) + "px");
    element.style.setProperty("--nosale-press-bottom", (bottom - shift) + "px");
    if (bottom < 2) {
      const rect = element.getBoundingClientRect();
      element.style.setProperty("--nosale-press-height", rect.height + "px");
      element.style.setProperty("--nosale-press-width", rect.width + "px");
      element.classList.add("nosale-press-fixed");
    }
    element.classList.add("nosale-pressed");
    pressed = element;
    return true;
  }

  document.addEventListener("pointerdown", event => {
    if (event.button !== 0 || !event.isPrimary) return;
    if (begin(event.target)) pointer = event.pointerId;
  }, true);
  function endPointer(event) {
    if (pointer === event.pointerId) release();
  }
  window.addEventListener("pointerup", endPointer, true);
  window.addEventListener("pointercancel", endPointer, true);
  document.addEventListener("pointerout", event => {
    if (pointer === event.pointerId && pressed && !pressed.contains(event.relatedTarget) && event.pointerType === "mouse") release();
  }, true);
  document.addEventListener("keydown", event => {
    if (event.repeat || (event.key !== " " && event.key !== "Enter")) return;
    if (event.key === " " && event.target instanceof Element && event.target.closest("a:not([role=button])")) return;
    if (begin(event.target)) keyboard = event.key;
  }, true);
  document.addEventListener("keyup", event => {
    if (keyboard === event.key) release();
  }, true);
  document.addEventListener("focusout", event => {
    if (pressed && pressed.contains(event.target) && !pressed.contains(event.relatedTarget)) release();
  });
  document.addEventListener("visibilitychange", () => { if (document.hidden) release(); });
  window.addEventListener("blur", release);
  window.addEventListener("pagehide", release);
  document.documentElement.dataset.nosaleButtonPress = "ready";
})();
