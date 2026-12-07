// Keep the desk open while its assigned board boots or reconnects.
(() => {
  // The competition origin has its own Lichtblick workspace. Start with the editing sidebars closed.
  try {
    if (!localStorage.getItem("rtk-desk-workspace-v1")) {
      const saved = JSON.parse(localStorage.getItem("fox.workspace") || '{"state":{},"version":1}');
      const sides = saved.state.sidebars ||= {};
      for (const side of ["left","right"]) sides[side] = {...sides[side], open:false};
      localStorage.setItem("fox.workspace", JSON.stringify(saved));
      localStorage.setItem("rtk-desk-workspace-v1", "1");
    }
  } catch { /* The desk also works with volatile browser storage. */ }
  const status = document.getElementById("competition-state");
  const deskTitle = document.title;
  const title = document.querySelector("title");
  new MutationObserver(() => {
    if (document.title !== deskTitle) document.title = deskTitle;
  }).observe(title, {childList:true, characterData:true, subtree:true});
  let nextAttempt = 0;
  const setStatus = (text, tone) => {
    status.textContent = text;
    status.dataset.tone = tone;
    if (window.rtkBoardReady && tone !== "online") window.dispatchEvent(new Event("rtk-disconnect"));
    window.rtkBoardReady = tone === "online";
  };
  async function poll() {
    try {
      const response = await fetch("state", {cache: "no-store", signal: AbortSignal.timeout(3500)});
      if (response.status === 409) {
        setStatus("Назначение платы изменилось", "offline");
        location.replace("/");
        return;
      }
      if (!response.ok) throw new Error();
      const state = await response.json();
      if (!state.online) {
        nextAttempt = 0;
        setStatus("Плата не на связи · ждём подключения", "offline");
      } else if (state.bridge && state.navigation) {
        setStatus("Плата на связи", "online");
      } else if (!state.web) {
        setStatus("Плата на связи · веб-служба недоступна", "waiting");
      } else if (!state.navigation && ["inactive","failed","not-found"].includes(state.launcher)) {
        setStatus(state.launcher === "failed" ? "Ошибка загрузчика пульта" : "Загрузчик пульта остановлен", "waiting");
      } else {
        setStatus("Плата на связи · запускается пульт", "waiting");
        if (state.navigation && !document.hidden && Date.now() >= nextAttempt) {
          nextAttempt = Date.now() + 15000;
          const opening = await fetch("connect", {
            method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
            signal: AbortSignal.timeout(5000),
          });
          if (!opening.ok) setStatus("Загрузчик не ответил · повторяем подключение", "waiting");
        }
      }
    } catch {
      setStatus("Нет связи с пультом команды", "offline");
    }
    setTimeout(poll, 2500);
  }
  poll();
})();
