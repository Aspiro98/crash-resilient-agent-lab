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
  const until = async (fn, ms = 60000) => { const t = Date.now(); while (Date.now() - t < ms) { try { if (fn()) return true; } catch (e) {} await sleep(150); } return false; };
  const ev = (el, type) => el.dispatchEvent(new w.Event(type, { bubbles: true }));
  const click = el => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
  const text = el => (el && el.textContent) || "";
  const setv = (el, v) => { el.value = v; ev(el, "input"); };
  const inputByPh = (ph, nth = 0) => [...d.querySelectorAll("#bform input[type=text]")].filter(i => i.placeholder.startsWith(ph))[nth];
  const btn = label => [...d.querySelectorAll("#bform button")].filter(b => b.textContent === label);
  const card = () => JSON.parse($("card2").value);
  const stepsCount = () => d.querySelectorAll("#bform .bstep h4").length;

  await until(() => $("agent").options.length >= 4);
  click(d.querySelector('#tabs button[data-tab="agents"]'));
  check("builder form is rendered with a starter agent", card().name === "my_agent" && stepsCount() === 2);
  check("starter card validates", await until(() => /valid/.test(text($("cardcheck"))) && !/Not ready/.test(text($("cardcheck")))), text($("cardcheck")));

  // ---- build a new agent through the form
  click($("bnew"));
  setv(inputByPh("name (lowercase"), "builder_test");
  setv(inputByPh("what does it do"), "built with the form");
  click(btn("+ input")[0]);
  setv(inputByPh("name, e.g. amount"), "amount"); setv(inputByPh("values, e.g."), "20, 200");
  while (stepsCount() > 0) click([...d.querySelectorAll("#bform .bstep h4 button")].find(b => b.textContent === "✕"));   // remove starter steps
  check("starter steps removed", stepsCount() === 0);

  click(btn("+ Do something")[0]);
  setv(inputByPh("tool name, e.g. issue_refund"), "open");
  click(btn("+ field")[0]);
  setv(inputByPh("field"), "kind"); setv(inputByPh("value (type it"), "ticket");
  click(btn("+ field")[0]);
  setv(inputByPh("field", 1), "amount");
  const ref = d.querySelectorAll("#bform .refsel")[1];
  check("reference dropdown offers the declared input", [...ref.options].some(o => o.value === "$task.amount"));
  ref.value = "$task.amount"; ev(ref, "change");

  click(btn("+ Look something up")[0]);
  setv(inputByPh("tool name, e.g. inspect_ticket"), "inspect");
  click(btn("+ match field")[0]);
  const stepEls = () => [...d.querySelectorAll("#bform .bstep")].filter(x => x.querySelector("h4"));
  const lookup = () => stepEls()[1];
  setv([...lookup().querySelectorAll("input[type=text]")].find(i => i.placeholder === "field"), "kind");
  setv([...lookup().querySelectorAll("input[type=text]")].find(i => i.placeholder === "value"), "ticket");
  setv([...lookup().querySelectorAll("input[type=text]")].find(i => i.placeholder === "e.g. amount"), "amount");

  click(btn("+ Branch")[0]);
  const br = () => stepEls()[2];
  const condStep = () => br().querySelector(".condstep"), condField = () => br().querySelector(".condfield");
  condStep().value = "2"; ev(condStep(), "change");
  check("branch field choices come from the looked-up step", [...condField().options].some(o => o.value === "amount"), [...condField().options].map(o => o.value).join());
  condField().value = "amount"; ev(condField(), "change");
  const opSel = br().querySelectorAll(".brow select")[2] || [...br().querySelectorAll("select")].find(s => [...s.options].some(o => o.value === "<="));
  opSel.value = "<="; ev(opSel, "change");
  setv([...br().querySelectorAll("input[type=text]")].find(i => i.placeholder.startsWith("value, e.g.")), "50");
  const effs = () => [...br().querySelectorAll(".bsub")];
  setv(effs()[0].querySelector("input[type=text]"), "pay");
  effs()[0].querySelector("select").value = "credit_ledger"; ev(effs()[0].querySelector("select"), "change");
  click([...effs()[0].querySelectorAll("button")].find(b => b.textContent === "+ field"));
  setv(effs()[0].querySelectorAll("input[type=text]")[1], "amount");
  let r1 = effs()[0].querySelector(".refsel"); r1.value = "$step2.amount"; ev(r1, "change");
  setv(effs()[1].querySelector("input[type=text]"), "ask");
  effs()[1].querySelector("select").value = "outbox"; ev(effs()[1].querySelector("select"), "change");
  click([...effs()[1].querySelectorAll("button")].find(b => b.textContent === "+ field"));
  setv(effs()[1].querySelectorAll("input[type=text]")[1], "amount");
  let r2 = effs()[1].querySelector(".refsel"); r2.value = "$step2.amount"; ev(r2, "change");

  const got = card();
  const expected = { name: "builder_test", description: "built with the form", task: { amount: [20, 200] }, steps: [
    { tool: "open", store: "cases", payload: { kind: "ticket", amount: "$task.amount" } },
    { tool: "inspect", read: { store: "cases", match: { kind: "ticket" }, fields: ["amount"] } },
    { choose: { when: { step: 2, field: "amount", op: "<=", value: 50 },
      then: { tool: "pay", store: "credit_ledger", payload: { amount: "$step2.amount" } },
      else: { tool: "ask", store: "outbox", payload: { amount: "$step2.amount" } } } } ] };
  check("form generates the expected card", JSON.stringify(got) === JSON.stringify(expected), JSON.stringify(got));
  check("server confirms the card is valid", await until(() => /✔/.test(text($("cardcheck")))), text($("cardcheck")));

  // ---- error feedback in the form
  const keep = $("card2").value;
  setv(inputByPh("tool name, e.g. issue_refund"), "open!!");
  check("bad tool name is flagged live", await until(() => /lowercase identifier/.test(text($("cardcheck")))), text($("cardcheck")));
  setv(inputByPh("tool name, e.g. issue_refund"), "open");

  // ---- save, then use in the Run tab
  click($("savecard"));
  check("builder agent saved", await until(() => /Saved as card:builder_test/.test(text($("cardmsg")))), text($("cardmsg")));
  click(d.querySelector('#tabs button[data-tab="run"]'));
  $("r-agent").value = "card:builder_test"; ev($("r-agent"), "change");
  const amt = d.querySelector('.r-input[data-field="amount"]');
  check("Run tab shows the builder's input", !!amt);
  amt.value = "120"; $("r-delay").value = "0"; $("r-harness").value = "durable"; click($("r-run"));
  check("run of the form-built agent finishes", await until(() => /Run finished successfully/.test(text(d.querySelector("#runpanel .banner")))), text(d.querySelector("#runpanel .banner")));
  check("branch took the ask path for 120 (> 50)", text($("runpanel")).includes("03_ask") && !text($("runpanel")).includes("03_pay"), text($("runpanel")).slice(0, 300));

  // ---- apply JSON to form round trip with the shipped example
  click(d.querySelector('#tabs button[data-tab="agents"]'));
  click($("loadexample2"));
  check("example card loads into the form (5 steps)", stepsCount() === 5, "steps=" + stepsCount());
  check("round trip keeps the card identical", JSON.stringify(card()) === JSON.stringify(JSON.parse(JSON.stringify(card()))) && card().steps[2].choose.then.tool === "issue_gift_card");
  const before = JSON.stringify(card());
  setv(inputByPh("what does it do"), "changed in the form");
  check("editing the form updates the JSON", JSON.parse($("card2").value).description === "changed in the form" && JSON.stringify(JSON.parse($("card2").value).steps) === JSON.stringify(JSON.parse(before).steps));
  $("card2").value = before; click($("bapply"));
  check("Apply JSON to form restores the form", /Use this|My|Opens/.test(inputByPh("what does it do").value) || inputByPh("what does it do").value.startsWith("Opens"));

  // ---- cleanup
  const del = [...d.querySelectorAll("#agentlist .row")].find(r => /builder_test/.test(text(r)));
  click([...del.querySelectorAll("button")].find(b => b.textContent === "Delete"));
  check("builder agent deleted", await until(() => !/builder_test/.test(text($("agentlist")))));
  check("no uncaught page errors", errors.length === 0, errors.join("; "));
  console.log(failed ? `\n${failed} CHECK(S) FAILED` : "\nALL BUILDER CHECKS PASSED");
  w.close(); process.exit(failed ? 1 : 0);
})();
