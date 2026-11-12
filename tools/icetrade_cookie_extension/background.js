// ICETRADE Cookie Courier — шлёт куки icetrade.by (+ userAgent) на 127.0.0.1:9339.
// Прав: cookies (только icetrade.by) и alarms.
const HOST = "http://127.0.0.1:9339";
const ALARM = "icetrade-cookies";
const PUSH_INTERVAL_MINUTES = 1;

async function push() {
  try {
    const cookies = await chrome.cookies.getAll({ domain: "icetrade.by" });
    if (!cookies || !cookies.length) return;
    const payload = cookies.map((c) => ({
      name: c.name,
      value: c.value,
      domain: c.domain,
      path: c.path,
      secure: c.secure,
      httpOnly: c.httpOnly,
      session: c.session,
      expirationDate: c.expirationDate,
    }));
    await fetch(HOST + "/cookies", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: "icetrade.by",
        receivedAt: Date.now(),
        userAgent: typeof navigator !== "undefined" ? navigator.userAgent : "",
        cookies: payload,
      }),
    });
  } catch (_err) {
    // localhost слушатель может быть не запущен — молча пропускаем.
  }
}

chrome.runtime.onInstalled.addListener(async () => {
  await chrome.alarms.create(ALARM, { periodInMinutes: PUSH_INTERVAL_MINUTES });
  push();
});
chrome.runtime.onStartup.addListener(() => push());
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM) push();
});