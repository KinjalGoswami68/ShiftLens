import { useState, type ReactNode } from "react";
import { Hub } from "./Hub";
import { InstallBox } from "./InstallBox";
import { LINKS } from "./links";

// Everything below the first screen. Only what is live today; numbers are the real ones
// (incident #9 on the demo bot, docs/SCORECARD.md). Plain sentences, no dates, chatbots only.

const PAD = "px-[72px] phone:px-5";

function Label({ children }: { children: ReactNode }) {
  return <p className="m-0 font-mono text-[13px] tracking-[.02em] text-mut phone:text-[12px]">{children}</p>;
}

function Heading({ id, children }: { id: string; children: ReactNode }) {
  return (
    <h2 id={id} className="m-0 max-w-[760px] font-disp text-[48px] leading-[1.08] font-bold tracking-[-.035em] text-balance phone:text-[30px] phone:leading-[1.12]">
      {children}
    </h2>
  );
}

function Section({ id, label, title, intro, children, wide = false }: {
  id: string; label?: string; title: ReactNode; intro?: ReactNode; children: ReactNode; wide?: boolean;
}) {
  return (
    <section id={id} aria-labelledby={`${id}-h`} className={`${PAD} py-24 phone:py-16`}>
      <div className={`mx-auto flex ${wide ? "max-w-[1160px]" : "max-w-[1000px]"} flex-col items-center gap-5 text-center`}>
        {label && <Label>{label}</Label>}
        <Heading id={`${id}-h`}>{title}</Heading>
        {intro && <p className="m-0 max-w-[640px] text-[18px] leading-[1.55] text-balance text-mut phone:text-[16px]">{intro}</p>}
        <div className="mt-6 w-full phone:mt-3">{children}</div>
      </div>
    </section>
  );
}

const CARD = "rounded-[20px] bg-card shadow-[inset_0_0_0_1px_var(--line)]";

function Arrow() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true" className="inline-block align-[-2px]">
      <path d="M5 12h14M13 6l6 6-6 6" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function TextLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a href={href} className="inline-flex items-center gap-1.5 font-medium text-acc underline decoration-1 underline-offset-4 hover:decoration-2">
      {children} <Arrow />
    </a>
  );
}

/* ---- 1. facts strip ---- */
const FACTS = [
  "Free and open source (MIT)",
  "Detection is math. No AI call per answer.",
  "Hosted, or fully on your own computer",
  "Incident notes show the answers that changed",
];

function Facts() {
  return (
    <section aria-labelledby="facts-h" className={`${PAD} pt-6 pb-4`}>
      <h2 id="facts-h" className="sr-only">What ShiftLens does differently</h2>
      <ul className="mx-auto m-0 grid max-w-[1160px] list-none grid-cols-4 gap-4 p-0 max-[1100px]:grid-cols-2 phone:grid-cols-1">
        {FACTS.map(f => (
          <li key={f} className={`${CARD} flex items-center p-6 text-left`}>
            <h3 className="m-0 font-disp text-[19px] leading-[1.3] font-bold tracking-[-.015em]">{f}</h3>
          </li>
        ))}
      </ul>
    </section>
  );
}

/* ---- 2. how it works ---- */
const STEPS = [
  { n: "01", t: "Add two lines to your bot",
    d: <>Install the SDK and call <code className="font-mono text-[.92em] [overflow-wrap:anywhere]">shiftlens.auto(prompt_version="v1")</code>. After about 30 answers it knows your bot's usual answers.</> },
  { n: "02", t: "Change a prompt or a model",
    d: <>When you change <code className="font-mono text-[.92em]">prompt_version</code> or the model, ShiftLens compares the first 10 answers on the new version with the answers from before, and again after 30.</> },
  { n: "03", t: "See which answers changed",
    d: <>If they differ, it opens one incident, names the likely cause and lists the answers.</> },
];

// The demo video shows the old landing page: hidden until it is re-recorded.
const SHOW_VIDEO = false;

function DemoVideo() {
  const [play, setPlay] = useState(false);
  return (
    <div className={`${CARD} mx-auto mt-8 w-full max-w-[880px] overflow-hidden p-2`}>
      <div className="relative aspect-video overflow-hidden rounded-[14px] bg-term">
        {play ? (
          <video controls autoPlay playsInline width={1280} height={720} poster="demo/poster.jpg" className="block size-full"
            aria-label="ShiftLens demo video, 82 seconds, no sound, captions in the picture">
            <source src="demo/shiftlens-demo.mp4" type="video/mp4" />
            <track kind="captions" src="demo/captions.vtt" srcLang="en" label="English" />
          </video>
        ) : (
          <button type="button" onClick={() => setPlay(true)} className="group block size-full"
            aria-label="Watch the demo video: 82 seconds, no sound, captions in the picture">
            <img src="demo/poster.jpg" alt="" width={1280} height={720} loading="lazy" decoding="async" className="block size-full object-cover" />
            <span className="absolute inset-0 flex items-center justify-center">
              <span className="flex h-14 items-center gap-2.5 rounded-full bg-ink px-6 text-[16px] font-semibold text-bg shadow-(--shadow) group-hover:opacity-90">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 4.5v15l12.5-7.5z" /></svg>
                Watch the demo
              </span>
            </span>
          </button>
        )}
      </div>
      <p className="m-0 px-3 pt-2.5 pb-1 text-center font-mono text-[12.5px] text-mut">82 seconds · no sound · captions in the picture</p>
    </div>
  );
}

function HowItWorks() {
  return (
    <Section id="how" title="How it works">
      <ol className="m-0 grid list-none grid-cols-3 gap-4 p-0 text-left max-[1000px]:grid-cols-1">
        {STEPS.map(s => (
          <li key={s.n} className={`${CARD} p-7 phone:p-6`}>
            <span className="inline-flex h-8 items-center rounded-full bg-chip px-3 font-mono text-[13px] font-medium">{s.n}</span>
            <h3 className="mt-4 mb-0 font-disp text-[22px] leading-[1.2] font-bold tracking-[-.02em]">{s.t}</h3>
            <p className="mt-3 mb-0 text-[15.5px] leading-[1.6] text-mut">{s.d}</p>
          </li>
        ))}
      </ol>
      <p className="mx-auto mt-6 mb-0 max-w-[640px] text-[16px] leading-[1.55] text-mut">
        Example from the demo bot: after prompt v2, every answer added a Winter Sale promotion.
      </p>
      {SHOW_VIDEO && <DemoVideo />}
    </Section>
  );
}

/* ---- 3. what an incident looks like ---- */
function IncidentShot() {
  return (
    <Section id="incident" label="the incident page" title="An incident from the demo bot" wide
      intro="Prompt v2 made the Volt support bot add a sale promotion to every answer. This is the page ShiftLens opened for it.">
      <figure className={`${CARD} m-0 overflow-hidden p-2`}>
        <picture>
          <source media="(max-width: 700px)" srcSet="landing/app-incident-note.webp" width={560} height={521} />
          <source srcSet="landing/app-incident-720.webp 720w, landing/app-incident.webp 1440w" sizes="(max-width: 1240px) 92vw, 1144px" width={1440} height={900} />
          <img src="landing/app-incident.webp" width={1440} height={900} loading="lazy" decoding="async"
            className="block h-auto w-full rounded-[14px]"
            alt="Incident #9 on the demo bot. The investigation note says prompt_change with confidence 0.90: 'Prompt version v2 adds unwanted promotional content to answers', with three findings (answers alike 0.79, content shift 0.87, median length 206 to 313 characters), a suggested check and example requests. Next to it, answers from prompt v2 that open with a Winter Sale promotion, beside normal answers from v1." />
        </picture>
      </figure>
      <p className="mt-6 mb-0"><TextLink href={`${LINKS.demo}#/incidents/9`}>Open this incident in the live demo</TextLink></p>
    </Section>
  );
}

/* ---- 4. scorecard (docs/SCORECARD.md: the production pipeline, scripted scenarios, one run each) ---- */
const CATCHES = [
  "A prompt change, when you set prompt_version: caught within the first 10 answers.",
  "A model swap: caught by the 30-answer check.",
  "Without prompt_version, our tests still caught every prompt change, after 5 to 39 answers (median 14).",
];
const MISSES = [
  "False alarms: about 1 in 7 of our test bots raised a false incident at some point, roughly 1 per 1,800 "
    + "normal answers. A prompt_version change that didn't change the answers raised one on about 4 in 100 test bots.",
  "A change in what users ask about: it notices, but can't name the cause.",
  "A change during the first 30 answers: it's still learning, so the change can become part of normal.",
  "Wrong facts: change detection doesn't check facts. Spot-checks catch some when you send your documents.",
];

function ScoreList({ title, items }: { title: string; items: readonly string[] }) {
  return (
    <div className={`${CARD} p-7 text-left phone:p-6`}>
      <h3 className="m-0 font-disp text-[22px] leading-[1.2] font-bold tracking-[-.02em]">{title}</h3>
      <ul className="mt-4 mb-0 flex list-disc flex-col gap-2.5 pl-5 text-[15.5px] leading-[1.55] text-mut marker:text-acc">
        {items.map(t => <li key={t}>{t}</li>)}
      </ul>
    </div>
  );
}

function Scorecard() {
  return (
    <Section id="scorecard" label="scorecard" title="What it catches and what it misses">
      <div className="grid grid-cols-2 gap-4 max-[1000px]:grid-cols-1">
        <ScoreList title="Catches" items={CATCHES} />
        <ScoreList title="Misses" items={MISSES} />
      </div>
      <p className="mx-auto mt-6 mb-0 max-w-[720px] text-[15px] leading-[1.55] text-mut">
        Tested through the same code the server runs: scripted changes on test bots built from two datasets,
        with about 1 and about 7 days of history, and 360 test bots on normal traffic for false alarms.
      </p>
      <p className="mt-4 mb-0"><TextLink href={LINKS.scorecard}>Full results</TextLink></p>
    </Section>
  );
}

/* ---- 5. your data ---- */
const DATA = [
  { t: "What is stored", d: "Each question and answer your bot sends, as text, plus two embeddings, in a database in Singapore (Supabase). The incident page shows the exact answers, so they are kept." },
  { t: "Who can see a bot", d: "You, once the bot is on your GitHub account; anyone who has the bot's key; and the person who runs ShiftLens, who can read the database. The Volt demo bot is public." },
  { t: "What goes to an AI provider", d: "Groq (open-weight models) gets example answers when an investigation note is written, and a sample of answers for spot-checks." },
  { t: "Never stored", d: "Documents you pass as context, the questions you ask about an incident, and anything pasted into Try without code. The site uses no cookies and no analytics." },
  { t: "Alerts", d: "Your Slack, Discord or webhook address is stored encrypted and never shown again. Alerts go only to the address you set." },
  { t: "Deleting", d: "Delete a bot from your account page, or with its key through the API: everything stored for it goes. A bot that sends no answers is deleted after 7 days." },
];

function YourData() {
  return (
    <Section id="data" label="your data" title="What happens to your data" wide
      intro="What is stored, who can see it and how to delete it. The privacy page has every detail.">
      <dl className="m-0 grid grid-cols-3 gap-4 text-left max-[1000px]:grid-cols-2 phone:grid-cols-1">
        {DATA.map(x => (
          <div key={x.t} className={`${CARD} p-6`}>
            <dt className="font-mono text-[13px] font-medium text-acc">{x.t}</dt>
            <dd className="mt-2.5 mb-0 ml-0 text-[15px] leading-[1.6]">{x.d}</dd>
          </div>
        ))}
      </dl>
      <div className={`${CARD} mt-4 p-6 text-left`}>
        <p className="m-0 font-mono text-[13px] font-medium text-acc">Local mode</p>
        <p className="mt-2.5 mb-0 text-[15px] leading-[1.6]">With <code className="font-mono text-[.92em]">pip install "shiftlens[local]"</code>, answers, baselines and incidents stay in a file on your computer, and nothing reaches our systems. Two things leave it: a one-time model download from Hugging Face, and the alerts you send to your own Slack, Discord or webhook.</p>
      </div>
      <p className="mt-6 mb-0"><TextLink href="privacy/">Read the privacy page</TextLink></p>
    </Section>
  );
}

/* ---- 6. FAQ ---- */
const FAQ: { q: string; a: ReactNode }[] = [
  { q: "What do I add to my bot?",
    a: <>Two lines: <code className="font-mono text-[.92em]">import shiftlens</code> and <code className="font-mono text-[.92em]">shiftlens.auto(prompt_version="v1")</code>. That covers OpenAI (chat completions and the Responses API), Anthropic and Groq calls, streaming included, and sends the model name as <code className="font-mono text-[.92em]">model_version</code> by itself. When you change the prompt, change <code className="font-mono text-[.92em]">prompt_version</code> too (for example to <code className="font-mono text-[.92em]">"v2"</code>), so it can tell you a prompt change is the likely cause. For anything else, call <code className="font-mono text-[.92em]">shiftlens.track(question, answer)</code> or send one HTTP request.</> },
  { q: "How long before it works?",
    a: <>Checks for empty answers, refusals, error text, repeated or garbled text and off-topic answers run from the first answer. Change detection needs at least 30 answers sent over at least 2 hours, and longer if your bot's answers vary a lot. You can import old answers to skip the wait.</> },
  { q: "Does it detect hallucinations?",
    a: <>No. It tells you when answers changed compared with your bot's usual answers, and shows which ones. It also spot-checks a sample of answers against the question, and against your documents if you send them. Those results say "likely", never "wrong".</> },
  { q: "What does it cost?",
    a: <>Nothing. It runs on free tiers, so there are limits: 20 investigations a day across all bots and 30 spot-checks per bot a day. The server sleeps outside 09:00 to 21:00 IST, and the first request after that takes about a minute.</> },
  { q: "Who can see my data?",
    a: <>Your bot's questions and answers are stored in the ShiftLens database so incidents can show them. In the app, only your account or someone with your bot's key can see a bot's data. The person who runs ShiftLens can read the database. Investigations and spot-checks send some answers to Groq. The <a href="privacy/" className="text-acc underline underline-offset-4">privacy page</a> has the details.</> },
  { q: "Can it run on my own computer instead?",
    a: <>Yes. Install with <code className="font-mono text-[.92em]">pip install "shiftlens[local]"</code>, run <code className="font-mono text-[.92em]">shiftlens local setup</code> once, and use <code className="font-mono text-[.92em]">shiftlens.auto(mode="local", prompt_version="v1")</code> in your bot. Answers and incidents stay in a file on your computer, and nothing reaches our systems. Two things leave it: a one-time model download, and the alerts you send to your own Slack, Discord or webhook. It needs Python 3.10 or newer and about 250 to 300 MB for the packages and the model. Notes are written by rules with no AI provider, and you read incidents in the terminal. <code className="font-mono text-[.92em]">shiftlens local demo</code> shows an alert in under a minute. <a href={LINKS.localMode} className="text-acc underline underline-offset-4">Read the local mode docs</a></> },
  { q: "What if it can't find the cause?",
    a: <>It says "unknown" and still lists what changed, with the answers. The AI that writes the note can lower the confidence score but can't raise it. If the AI provider is down, you get a note written by rules only.</> },
  { q: "How is this different from tracing and eval tools?",
    a: <>Tracing tools record every call so you can look inside it. Eval tools score answers against tests you write. ShiftLens needs no tests. It learns from live traffic and tells you when the answers change. You can run it next to either.</> },
];

function Faq() {
  return (
    <Section id="faq" label="faq" title="Questions">
      <div className="mx-auto flex max-w-[820px] flex-col gap-3 text-left">
        {FAQ.map(f => (
          <details key={f.q} className={`${CARD} group px-6 open:pb-5 phone:px-5`}>
            <summary className="flex min-h-[64px] cursor-pointer list-none items-center justify-between gap-4 py-3 text-[17px] font-medium [&::-webkit-details-marker]:hidden phone:text-[16px]">
              {f.q}
              <span aria-hidden="true" className="flex size-8 flex-none items-center justify-center rounded-full bg-chip transition-transform group-open:rotate-45 motion-reduce:transition-none">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none"><path d="M12 5v14M5 12h14" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" /></svg>
              </span>
            </summary>
            <p className="m-0 text-[15.5px] leading-[1.65] text-mut">{f.a}</p>
          </details>
        ))}
      </div>
    </Section>
  );
}

/* ---- 7. closing ---- */
function Closing() {
  return (
    <section aria-labelledby="close-h" className={`${PAD} pt-10 pb-24 phone:pb-16`}>
      <div className={`${CARD} mx-auto flex max-w-[1000px] flex-col items-center gap-5 px-8 py-16 text-center phone:px-4 phone:py-12`}>
        <h2 id="close-h" className="m-0 max-w-[700px] font-disp text-[48px] leading-[1.08] font-bold tracking-[-.035em] text-balance phone:text-[30px]">
          Try it on your own bot.
        </h2>
        <p className="m-0 text-[18px] leading-[1.55] text-mut phone:text-[16px]">Two lines of Python. Free.</p>
        <div className="mt-2 flex items-center gap-3 phone:w-full phone:flex-col phone:items-stretch phone:gap-2.5">
          <a href={LINKS.demo}
            className="flex h-[54px] items-center gap-2.5 rounded-full bg-ink px-[26px] text-[16px] font-semibold text-bg hover:text-bg hover:opacity-90 phone:h-[52px] phone:justify-center">
            See the live demo <Arrow />
          </a>
          <InstallBox />
        </div>
      </div>
    </section>
  );
}

/* ---- 8. footer ---- */
const COLS = [
  { h: "Product", links: [["Live demo", LINKS.demo], ["Try without code", "app/#/try"], ["Scorecard", LINKS.scorecard]] },
  { h: "Developers", links: [["GitHub", LINKS.github], ["API docs", `${LINKS.github}/blob/main/docs/API.md`], ["SDK", "https://pypi.org/project/shiftlens/"]] },
  { h: "Trust", links: [["Privacy", "privacy/"], ["MIT licence", `${LINKS.github}/blob/main/LICENSE`]] },
  { h: "Contact", links: [["X (Twitter)", "https://x.com/KGoswami70"]] },
] as const;

function Footer() {
  return (
    <footer className={`${PAD} border-t border-line py-14 phone:py-10`}>
      <div className="mx-auto grid max-w-[1160px] grid-cols-[1.4fr_repeat(4,1fr)] gap-8 max-[900px]:grid-cols-2 phone:gap-7">
        <div className="max-[900px]:col-span-2">
          <p className="m-0 font-disp text-[20px] font-bold tracking-[-.04em]">ShiftLens</p>
          <p className="mt-2 mb-0 max-w-[260px] text-[14.5px] leading-[1.55] text-mut">Know when a prompt or model change shifts your chatbot's answers.</p>
        </div>
        {COLS.map(c => (
          <nav key={c.h} aria-label={c.h}>
            <p className="m-0 font-mono text-[12.5px] text-mut">{c.h}</p>
            <ul className="mt-3 mb-0 flex list-none flex-col gap-2 p-0 text-[15px]">
              {c.links.map(([t, h]) => <li key={t}><a href={h} className="inline-block py-0.5">{t}</a></li>)}
            </ul>
          </nav>
        ))}
      </div>
    </footer>
  );
}

export function Below() {
  return (
    <>
      <Facts />
      <HowItWorks />
      <Hub />
      <IncidentShot />
      <Scorecard />
      <YourData />
      <Faq />
      <Closing />
    </>
  );
}

export { Footer };
