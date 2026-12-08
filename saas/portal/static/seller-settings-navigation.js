(() => {
  "use strict";
  const payment=document.getElementById("subscription-payment");
  if(!payment) return;
  const open=()=>{if(location.hash==="#subscription-payment") payment.open=true;};
  document.querySelectorAll("[data-payment-open]").forEach(link=>link.addEventListener("click",()=>{payment.open=true;}));
  window.addEventListener("hashchange",open);
  open();
})();
