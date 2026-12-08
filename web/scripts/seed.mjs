// Fills the fake with a believable instance: a tree a few levels deep with colours, something
// that needs Alan, something running, something waiting, older conversations, pins.
import { fileURLToPath } from "node:url";
import { Control } from "./control.mjs";

const HOUR = 3600, DAY = 86400;

const FUNDS = `Here is how the three candidates compare for a Roth IRA held for 25 years or more.

| Fund | Expense ratio | Holdings | Domicile |
|---|---|---|---|
| VTI | 0.03% | 3,600 | US |
| VXUS | 0.05% | 8,500 | US |
| VT | 0.06% | 9,800 | US |

**Short version:** VT alone is the simplest choice. Splitting into VTI and VXUS saves about 0.02% a year and lets you set the US share yourself.

A sketch of what the cost difference means on $7,000 a year:

\`\`\`python
def cost(balance, ratio, years=25, growth=0.06):
    paid = 0.0
    for _ in range(years):
        balance = balance * (1 + growth) + 7000
        paid += balance * ratio
    return round(paid)

cost(0, 0.0006) - cost(0, 0.0004)   # about 1,150 dollars over 25 years
\`\`\`

Two things I did not check yet:

1. Whether your broker charges for buying VXUS.
2. The foreign tax credit, which a Roth cannot use; see [the Bogleheads note](https://www.bogleheads.org/wiki/Foreign_tax_credit).

Want me to look at either?`;

const LADDER = `A bond ladder is a set of bonds that mature one after another, so that one comes due every year.

- **Why:** you always know when the next amount arrives, and you never have to sell at a bad price.
- **How:** split the amount into equal parts and buy bonds maturing in 1, 2, 3, 4 and 5 years. When the first matures, buy a new 5-year one.
- **Where:** Treasuries directly, or defined-maturity funds such as \`IBTF\` and \`IBTG\`.

> A ladder trades a little yield for certainty about timing.

I can price a five-rung Treasury ladder with today's yields on Monday morning, when the market is open.`;

export async function seed(c = new Control()) {
  await c.reset();
  const root = await c.root();
  const id = async (title) => (await c.topicByTitle(title)).id;

  // ---- the tree. The fake starts with Main, Research, Shopping, Investing (Roth IRA, Taxes).
  await c.patch(`/topics/${await id("Research")}`, { title: "Health" });
  const investing = await id("Investing");
  const research = await id("Roth IRA");
  await c.patch(`/topics/${research}`, { title: "Research", settings: { color: "amber" } });
  const taxes = await id("Taxes");
  await c.patch(`/topics/${taxes}`, { title: "Taxes 2026", locked: true, settings: { color: null } });
  const funds = (await c.createTopic(research, "Index funds", { color: "cyan" })).id;
  const europe = (await c.createTopic(funds, "Europe")).id;
  const ucits = (await c.createTopic(europe, "UCITS, accumulating share classes")).id;
  await c.createTopic(funds, "United States");
  const bonds = (await c.createTopic(research, "Bonds")).id;
  const home = (await c.createTopic(root.id, "Home")).id;
  const chores = (await c.createTopic(home, "Chores")).id;
  const garden = (await c.createTopic(home, "Garden", { color: "green" })).id;
  const bookworm = (await c.createTopic(root.id, "Bookworm")).id;
  await c.createTopic(root.id, "coding");
  const trading = (await c.createTopic(root.id, "Trading", { notify: "needs_you" })).id;
  const krakow = (await c.createTopic(root.id, "Trip to Kraków")).id;
  const main = await id("Main"), shopping = await id("Shopping"), health = await id("Health");

  // ---- two weeks ago: what is now "Older"
  await c.chat(krakow, "Find flights to Kraków for the first week of October", "LOT flies direct on Tuesdays and Saturdays. The Saturday one leaves at 17:40 and is the cheapest at $640 return.", { title: "Flights to Kraków" });
  await c.chat(krakow, "And a hotel near the old town?", "Three within ten minutes' walk of the Rynek: Hotel Copernicus, PURO Kazimierz, and Hotel Stary.", { title: "Hotels near the old town" });
  await c.chat(research, "What is the 2026 Roth IRA contribution limit?", "$7,500 for 2026 if you are under 50, and $8,600 from 50 on. The income phase-out for single filers starts at $153,000.", { title: "Roth contribution limit for 2026" });
  await c.chat(research, "Backdoor Roth: do I need it?", "Not at your income. It only matters above the phase-out.", { title: "Backdoor Roth, do I need it" });
  await c.chat(main, "Summarise my week", "Three things stood out: the dentist follow-up, the Kraków booking, and the tax documents that arrived Thursday.", { title: "Weekly summary" });
  await c.chat(garden, "When do I prune the apple tree?", "Late winter, while it is dormant: February to early March where you live.", { title: "Pruning the apple tree" });
  await c.chat(bookworm, "What did I think of Piranesi?", "You gave it five stars in March and wrote: \"the House is the best character I have read in years\".", { title: "Notes on Piranesi" });
  await c.post(`/topics/${krakow}/close`);
  await c.advance(11 * DAY);

  // ---- earlier this week
  await c.chat(europe, "VWCE or a three-fund split?", "For a UCITS investor VWCE alone is fine. A split only pays off above about €100,000, where the lower fees of the parts outweigh the trouble of rebalancing.", { title: "VWCE or a three-fund split?" });
  const ladder = await c.chat(bonds, "How does a bond ladder work?", LADDER, { title: "Bond ladder, how it works", activity: [{ tool: "WebSearch", detail: "treasury ladder defined maturity etf" }, { tool: "Read", detail: "notes/bonds.md" }] });
  await c.chat(taxes, "Which documents do I still need for the 2026 return?", "Still missing: the 1099-INT from the savings account and the HSA form 5498-SA. Everything else is in `taxes/2026/`.", { title: "Documents still missing" });
  const log = await c.chat(bookworm, "Keep a reading log for me", "Started. Tell me when you finish something and I will add it.", { title: "Reading log" });
  await c.post("/_test/agent_message", { conversation_id: log.id, text: "Logged: book", count: 130 });
  await c.post(`/conversations/${log.id}/read`, { through: (await c.get(`/conversations/${log.id}`)).last_message.id });
  await c.advance(2 * DAY + 20 * HOUR);

  // ---- today
  const opens = await c.post("/_test/schedule", { topic_id: trading, kind: "cron", cron: "30 9 * * 1-5", prompt: "Market open check" });
  const market = await c.report(trading, "Futures are flat. Nothing on your watch list moved more than 1% overnight.", { title: "Market open check", schedule_id: opens.id });
  await c.post(`/conversations/${market.id}/read`, { through: (await c.get(`/conversations/${market.id}`)).last_message.id });
  await c.post("/_test/schedule", { topic_id: trading, conversation_id: market.id, kind: "cron", cron: "30 9 * * 1-5", prompt: "Market open check" });
  await c.post(`/schedules/${opens.id}/pause`);
  await c.post("/_test/schedule", { topic_id: bonds, conversation_id: ladder.id, kind: "once", fire_at: (await c.advance(0)).now + 2 * DAY, prompt: "Price a five-rung Treasury ladder" });
  await c.post("/_test/schedule", { topic_id: research, kind: "cron", cron: "0 8 1 1,4,7,10 *", prompt: "Quarterly rebalance reminder" });

  await c.report(health, "You slept 6 h 10 min, an hour less than your average. Resting heart rate 58.", { title: "Sleep, last night" });
  await c.report(health, "4,200 steps so far today. The week's average is 7,900.", { title: "Steps this week" });
  await c.advance(2 * HOUR);
  const briefing = await c.report(main, "Good morning. Two meetings today (10:00 design review, 14:30 dentist). Rain from 16:00. The Kraków flight dropped $40 overnight.", { title: "Morning briefing" });
  await c.advance(4 * HOUR);
  await c.chat(shopping, "Compare the DeWalt DCD800 and the Makita DDF487 for me", "Both are compact 18 V brushless drills.\n\n- **DeWalt DCD800:** 90 Nm, 1.2 kg bare, $149\n- **Makita DDF487:** 40 Nm, 1.1 kg bare, $119\n\nThe DeWalt is much stronger; the Makita is enough for furniture and shelves. Which of these two drills do you want?", { title: "Which of these two drills do you want?", read: false, activity: [{ tool: "WebSearch", detail: "DCD800 vs DDF487 torque weight" }, { tool: "WebFetch", detail: "dewalt.com/product/dcd800" }] });
  await c.advance(1 * HOUR);
  await c.chat(ucits, "Compare total expense ratios of the accumulating world funds", "VWCE 0.22%, IWDA 0.20%, SWRD 0.12%, FWRA 0.15%. SWRD and FWRA are the cheap ones; FWRA also holds emerging markets.", { title: "Total expense ratios, compared", read: false });
  await c.chat(bookworm, "Import my Goodreads export", "the export file has 14 rows I cannot parse (dates before 1970)", { title: "Import my Goodreads export", fail: true, read: false });
  await c.report(main, "The nightly backup finished: 412 MB, 3 min 20 s.", { title: "Nightly backup", origin: "system" });
  await c.advance(46 * 60);
  await c.post("/_test/reminder", { topic_id: chores, text: "Dishwasher finished an hour ago. Unload it?", step: "nag" });
  await c.advance(14 * 60);

  // ---- and one turn that is still running
  const roth = await c.chat(research, "Compare index funds for the Roth", FUNDS, { title: "Compare index funds for the Roth", activity: [{ tool: "WebSearch", detail: "total market index fund expense ratios" }, { tool: "Read", detail: "notes/roth.md" }, { tool: "WebFetch", detail: "investor.vanguard.com/vt" }] });
  await c.script(roth.id, [{ outcome: "reply", text: "No fee at Fidelity or Schwab for any of the three.", run_s: 6 * HOUR,
    activity: [{ tool: "Read", detail: "notes/roth.md" }, { tool: "WebSearch", detail: "VXUS purchase fee fidelity schwab" }, { tool: "WebFetch", detail: "fidelity.com/trading/commissions-margin-rates" }, { tool: "Bash", detail: "python tools/fees.py --fund VXUS" }] }]);
  await c.post(`/conversations/${roth.id}/messages`, { client_id: crypto.randomUUID(), text: "Yes, check whether my broker charges for VXUS", attachments: [] });

  await c.putInstructions(research, `# Research (Roth IRA)

- Alan holds the Roth for 25 years or more; favour low cost and simplicity over cleverness.
- Quote expense ratios to two decimals and say where each number came from.
- Never suggest individual stocks here; that belongs in Trading.
- When a question needs today's prices, say so and offer to check at market open.
`);
  await c.call("PUT", "/pins", { items: [{ kind: "conversation", id: briefing.id }, { kind: "topic", id: investing }, { kind: "conversation", id: roth.id }] });
  return { roth: roth.id, briefing: briefing.id, investing, research, chores, shopping };
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  await seed(new Control(process.env.CLAUB_FAKE_URL ?? "http://127.0.0.1:9421", process.env.CLAUB_DEV_TOKEN ?? "dev-token"));
  console.log("seeded");
}
