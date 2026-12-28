// Browser wait time includes transport. The result carries the server's own duration.
document.addEventListener("htmx:beforeSend", event => {
    const { elt, xhr } = event.detail;
    if (elt.id !== "ask-form") return;
    const clock = document.querySelector("#app .ask-time");
    if (!clock) return;
    const start = performance.now();
    function tick() {
        const seconds = Math.floor((performance.now() - start) / 1000);
        const minutes = Math.floor(seconds / 60);
        clock.textContent = minutes + ":" + String(seconds % 60).padStart(2, "0");
    }
    tick();
    const interval = setInterval(tick, 1000);
    xhr.addEventListener("loadend", () => {
        clearInterval(interval);
        clock.textContent = "";
    }, { once: true });
});
