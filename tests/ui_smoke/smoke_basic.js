const { JSDOM } = require("jsdom");
const base = process.argv[2];
let failed = 0;
const check = (name, ok, extra = "") => { console.log((ok ? "PASS " : "FAIL ") + name + (ok ? "" : "  " + extra)); if (!ok) failed++; };
const sleep = ms => new Promise(r => setTimeout(r, ms));
process.on("unhandledRejection", e => { console.log("FAIL unhandled rejection: " + (e && e.stack || e)); failed++; });

(async () => {
  const dom = await JSDOM.fromURL(base + "/", {
    runScripts: "dangerously", resources: "usable", pretendToBeVisual: true,
    beforeParse(w) { w.fetch = (u, o) => fetch(new URL(u, base), o); w.confirm = () => true; w.scrollTo = () => {}; }
  });
  const w = dom.window, d = w.document, $ = id => d.getElementById(id);
  const errors = []; w.addEventListener("error", e => errors.push(e.message));
  const until = async (fn, ms = 90000) => { const t = Date.now(); while (Date.now() - t < ms) { try { if (fn()) return true; } catch (e) {} await sleep(200); } return false; };
  const click = el => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const text = el => (el && el.textContent) || "";

  // ---- load
  check("page initialises (agents listed)", await until(() => $("agent").options.length >= 4));
  check("harness checkboxes rendered", d.querySelectorAll("#harnesses input").length === 3);
  check("harness switches rendered", d.querySelectorAll("#switches input").length === 3);
  check("step list matches agent", $("step").options.length === 4);

  // ---- Run tab: real run with custom input
  click(d.querySelector('#tabs button[data-tab="run"]'));
  check("run tab visible", $("tab-run").style.display === "block" && $("tab-test").style.display === "none");
  $("r-agent").value = "refund_bot"; $("r-agent").dispatchEvent(new w.Event("change"));
  check("run inputs follow the agent (amount field)", !!d.querySelector('.r-input[data-field="amount"]'));
  d.querySelector('.r-input[data-field="amount"]').value = "75";
  $("r-delay").value = "0"; $("r-harness").value = "durable";
  click($("r-run"));
  check("real run finishes", await until(() => /Run finished successfully/.test(text(d.querySelector("#runpanel .banner")))), text(d.querySelector("#runpanel .banner")));
  check("real run shows the approval path for amount 75", /request_approval/.test(text($("runpanel"))));
  check("run history lists the run", await until(() => d.querySelectorAll("#history tr").length >= 1));
  check("history row shows the input", /75/.test(text($("history"))));

  // ---- Crash test tab: naive vs durable
  click(d.querySelector('#tabs button[data-tab="test"]'));
  $("agent").value = "support_case"; $("agent").dispatchEvent(new w.Event("change"));
  $("boundary").value = "B"; $("step").value = "4"; $("delay").value = "0";
  click($("run"));
  check("crash test produces both verdicts", await until(() => d.querySelectorAll("#panels .banner.good, #panels .banner.bad").length === 2), [...d.querySelectorAll("#panels .banner")].map(text).join(" | "));
  const banners = [...d.querySelectorAll("#panels section")].map(s => [text(s.querySelector("h2")), text(s.querySelector(".banner"))]);
  const dur = banners.find(b => b[0] === "durable"), nai = banners.find(b => b[0] === "naive");
  check("durable recovered", dur && /RECOVERED/.test(dur[1]), JSON.stringify(banners));
  check("naive failed with duplicates", nai && /FAILED/.test(nai[1]) && /duplicate/.test(nai[1]), JSON.stringify(banners));
  check("duplicate rows highlighted for naive", d.querySelectorAll("#panels tr.dup").length > 0);

  // ---- Agents tab: save, list, delete a card
  click(d.querySelector('#tabs button[data-tab="agents"]'));
  const card = { name: "smoke_agent", description: "ui smoke test", task: { n: [1, 2] },
    steps: [{ tool: "make_a", store: "cases", payload: { kind: "a", n: "$task.n" } }, { tool: "make_b", store: "outbox", payload: { to: "x" } }] };
  $("card2").value = JSON.stringify(card); click($("savecard"));
  check("card saved and listed", await until(() => /smoke_agent/.test(text($("agentlist")))), text($("cardmsg")));
  check("saved agent appears in Run tab selector", [...$("r-agent").options].some(o => o.value === "card:smoke_agent"));
  $("card2").value = "{ not json"; click($("savecard"));
  await sleep(300);
  check("invalid JSON reported", /Not valid JSON/.test(text($("cardmsg"))));
  $("card2").value = JSON.stringify({ ...card, steps: [{ tool: "x", store: "users", payload: {} }, card.steps[1]] }); click($("savecard"));
  check("invalid card rejected with a clear error", await until(() => /store/.test(text($("cardmsg")))), text($("cardmsg")));
  const del = [...d.querySelectorAll("#agentlist .row")].find(r => /smoke_agent/.test(text(r))).querySelectorAll("button");
  click([...del].find(b => b.textContent === "Delete"));
  check("card deleted", await until(() => !/smoke_agent/.test(text($("agentlist")))));

  check("no uncaught page errors", errors.length === 0, errors.join("; "));
  console.log(failed ? `\n${failed} CHECK(S) FAILED` : "\nALL UI CHECKS PASSED");
  w.close(); process.exit(failed ? 1 : 0);
})();
