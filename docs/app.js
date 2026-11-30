/* Кнопка «Копировать» у каждого блока кода. */
document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll("pre").forEach(function (pre) {
    var holder = document.createElement("div");
    holder.style.position = "relative";
    pre.parentNode.insertBefore(holder, pre);
    holder.appendChild(pre);

    var button = document.createElement("button");
    button.type = "button";
    button.textContent = "Копировать";
    button.setAttribute("aria-label", "Скопировать код");
    Object.assign(button.style, {
      position: "absolute",
      top: "8px",
      right: "8px",
      padding: "5px 10px",
      font: "12px/1 'Segoe UI', sans-serif",
      color: "#8f9fb8",
      background: "#162034",
      border: "1px solid #22304a",
      borderRadius: "7px",
      cursor: "pointer",
      opacity: "0.85"
    });

    button.addEventListener("click", function () {
      var text = pre.innerText;
      var done = function (label) {
        button.textContent = label;
        setTimeout(function () { button.textContent = "Копировать"; }, 1600);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () { done("Готово"); },
                                                 function () { done("Не вышло"); });
      } else {
        var area = document.createElement("textarea");
        area.value = text;
        document.body.appendChild(area);
        area.select();
        try { document.execCommand("copy"); done("Готово"); }
        catch (e) { done("Не вышло"); }
        document.body.removeChild(area);
      }
    });

    holder.appendChild(button);
  });
});
