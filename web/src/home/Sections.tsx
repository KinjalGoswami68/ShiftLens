import { useState, type ReactNode } from "react";
import { InstallBox } from "./InstallBox";
import { LINKS } from "./links";

// Everything below the first screen. Only what is live today; numbers are the real ones
// (incident #9 on the demo bot, docs/SCORECARD.md).

const PAD = "px-[72px] phone:px-5";

function Label({ children }: { children: ReactNode }) {
  return <p className="m-0 font-mono text-[13px] tracking-[.02em] text-mut phone:text-[12px]">{children}</p>;
}

function Heading({ id, children }: { id: string; children: ReactNode }) {
  return (
    <h2 id={id} className="m-0 max-w-[760px] font-disp text-[48px] leading-[1.08] font-semibold tracking-[-.035em] text-balance phone:text-[30px] phone:leading-[1.12]">
      {children}
    </h2>
  );
}

function Section({ id, label, title, intro, children, wide = false }: {
  id: string; label: string; title: ReactNode; intro?: ReactNode; children: ReactNode; wide?: boolean;
}) {
  return (
    <section id={id} aria-labelledby={`${id}-h`} className={`${PAD} py-24 phone:py-16`}>
      <div className={`mx-auto flex ${wide ? "max-w-[1160px]" : "max-w-[1000px]"} flex-col items-center gap-5 text-center`}>
        <Label>{label}</Label>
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
  { t: "Detection is math, no AI call per answer",
    d: "Answers are compared with your bot's normal answers as numbers, on our own server. An AI model only writes the incident note and spot-checks a small sample." },
  { t: "One incident, not a flood",
    d: "Answers that change together become one incident. Slack gets at most three messages about it: opened, escalated, resolved." },
  { t: "Proof attached",
    d: "Every incident shows the changed answers next to normal ones, with the numbers behind each finding, so you can check it yourself." },
  { t: "Yours only",
    d: "Sign in with GitHub. Only your account lists your bots; a bot's key also opens its dashboard, so keep it private." },
];

function Facts() {
  return (
    <section aria-labelledby="facts-h" className={`${PAD} pt-6 pb-4`}>
      <h2 id="facts-h" className="sr-only">What ShiftLens does differently</h2>
      <ul className="mx-auto m-0 grid max-w-[1160px] list-none grid-cols-4 gap-4 p-0 max-[1100px]:grid-cols-2 phone:grid-cols-1">
        {FACTS.map(f => (
          <li key={f.t} className={`${CARD} p-6 text-left`}>
            <h3 className="m-0 font-disp text-[19px] leading-[1.25] font-semibold tracking-[-.015em]">{f.t}</h3>
            <p className="mt-2.5 mb-0 text-[15px] leading-[1.55] text-mut">{f.d}</p>
          </li>
        ))}
      </ul>
    </section>
  );
}

/* ---- 2. how it works, told with the demo bot ---- */
const STEPS = [
  { n: "01", t: "It learns what normal looks like",
    d: <>The Volt Electronics support bot (a demo bot fed with recorded answers) sends every answer with <code className="font-mono text-[.92em]">shiftlens.auto()</code>. After 30 answers ShiftLens starts flagging; by 12 Nov it knew the bot well enough to open incidents and post to Slack.</> },
  { n: "02", t: "Then a prompt change goes live",
    d: <>On 12 Nov prompt v2 went live and every answer carried a Winter Sale promotion. After the first 10 answers on v2: similarity to the old answers 0.87 (normal 0.95 or more), answers alike 0.79 (normal 0.60 or less), median length 206 to 313 characters.</> },
  { n: "03", t: "You get one incident, with the reason",
    d: <>Incident #9 opened (SEV2) with one Slack message: likely cause prompt change, confidence 0.90, three findings and the example answers behind them. It was resolved the same day, with 2 Slack messages in all.</> },
];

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
    <Section id="how" label="how it works" title="One real prompt change, start to finish."
      intro="Everything here happened on the live demo bot. You can open the same incident yourself.">
      <ol className="m-0 grid list-none grid-cols-3 gap-4 p-0 text-left max-[1000px]:grid-cols-1">
        {STEPS.map(s => (
          <li key={s.n} className={`${CARD} p-7 phone:p-6`}>
            <span className="inline-flex h-8 items-center rounded-full bg-chip px-3 font-mono text-[13px] font-medium">{s.n}</span>
            <h3 className="mt-4 mb-0 font-disp text-[22px] leading-[1.2] font-semibold tracking-[-.02em]">{s.t}</h3>
            <p className="mt-3 mb-0 text-[15.5px] leading-[1.6] text-mut">{s.d}</p>
          </li>
        ))}
      </ol>
      <DemoVideo />
    </Section>
  );
}

/* ---- 3. what an incident looks like ---- */
function IncidentShot() {
  return (
    <Section id="incident" label="the incident page" title="What you see when it fires." wide
      intro="Incident #9 in the live demo: the investigation note on the left, the changed answers next to normal ones on the right.">
      <figure className={`${CARD} m-0 overflow-hidden p-2`}>
        <picture>
          <source media="(max-width: 700px)" srcSet="landing/app-incident-note.webp" width={560} height={521} />
          <source srcSet="landing/app-incident-720.webp 720w, landing/app-incident.webp 1440w" sizes="(max-width: 1240px) 92vw, 1144px" width={1440} height={900} />
          <img src="landing/app-incident.webp" width={1440} height={900} loading="lazy" decoding="async"
            className="block h-auto w-full rounded-[14px]"
            alt="Incident #9 on the demo bot: SEV2, resolved, opened 12 Nov. The investigation note says prompt_change with confidence 0.90, 'Prompt version v2 adds unwanted promotional content to answers', with three findings, a suggested check and example requests. Next to it, answers from prompt v2 that open with a Winter Sale promotion, beside normal answers from v1." />
        </picture>
      </figure>
      <p className="mt-6 mb-0"><TextLink href={`${LINKS.demo}#/incidents/9`}>Open incident #9 in the live demo</TextLink></p>
    </Section>
  );
}

/* ---- 4. scorecard ---- */
const SCORES = [
  { n: "7 of 8", t: "causes named right", d: "\"not sure\" counts as right where the cause can't be known" },
  { n: "0 of 2", t: "false incidents on normal traffic", d: "more normal answers; a harmless version bump" },
  { n: "10", t: "answers to catch a prompt change", d: "when the bot sends prompt_version" },
];

function Scorecard() {
  return (
    <Section id="scorecard" label="scorecard" title="Measured, misses included."
      intro="8 scripted scenarios replayed through the production code: 300 normal answers, then 100 changed ones. One seed, so these are single runs, not rates.">
      <ul className="m-0 grid list-none grid-cols-3 gap-4 p-0 phone:grid-cols-1">
        {SCORES.map(s => (
          <li key={s.n} className={`${CARD} p-7 phone:p-6`}>
            <p className="m-0 font-disp text-[52px] leading-none font-semibold tracking-[-.04em] phone:text-[44px]">{s.n}</p>
            <p className="mt-3 mb-0 text-[16px] font-medium">{s.t}</p>
            <p className="mt-1.5 mb-0 text-[14.5px] leading-[1.5] text-mut">{s.d}</p>
          </li>
        ))}
      </ul>
      <p className="mx-auto mt-6 mb-0 inline-flex max-w-full flex-wrap items-center justify-center gap-x-3 gap-y-1 rounded-[20px] bg-chip px-5 py-3 text-[15px] leading-[1.5]">
        <span className="font-mono text-[12.5px] font-medium text-acc">weak spot</span>
        <span>topic shift: caught after 4 answers, but the note said "unknown".</span>
      </p>
      <p className="mt-6 mb-0"><TextLink href={LINKS.scorecard}>Full scorecard, including the misses</TextLink></p>
    </Section>
  );
}

/* ---- 5. your data ---- */
const DATA = [
  { t: "What is stored", d: "Each question and answer your bot sends, as text, plus two embeddings, in a database in Singapore (Supabase). The incident page shows the exact answers, so they are kept." },
  { t: "Who can see a bot", d: "You, once the bot is on your GitHub account; anyone who has the bot's key; and the person who runs ShiftLens, who can read the database. The Volt demo bot is public." },
  { t: "What goes to an AI provider", d: "Groq (open-weight models) gets example answers when an investigation note is written, and a sample of answers for spot-checks." },
  { t: "Never stored", d: "Documents you pass as context, the questions you ask about an incident, and anything pasted into Try without code. The site uses no cookies and no analytics." },
  { t: "Slack", d: "Your webhook is stored encrypted and never shown again. Messages go only to the webhook you set." },
  { t: "Deleting", d: "Delete a bot from your account page, or with its key through the API: everything stored for it goes. A bot that sends no answers is deleted after 7 days." },
];

function YourData() {
  return (
    <Section id="data" label="your data" title="Your data, in plain words." wide
      intro="Only what is true today. The privacy page has every detail.">
      <dl className="m-0 grid grid-cols-3 gap-4 text-left max-[1000px]:grid-cols-2 phone:grid-cols-1">
        {DATA.map(x => (
          <div key={x.t} className={`${CARD} p-6`}>
            <dt className="font-mono text-[13px] font-medium text-acc">{x.t}</dt>
            <dd className="mt-2.5 mb-0 ml-0 text-[15px] leading-[1.6]">{x.d}</dd>
          </div>
        ))}
      </dl>
      <p className="mt-6 mb-0"><TextLink href="privacy/">Read the privacy page</TextLink></p>
    </Section>
  );
}

/* ---- 6. FAQ ---- */
const FAQ: { q: string; a: ReactNode }[] = [
  { q: "What do I need to add to my bot?",
    a: <>Two lines of Python: <code className="font-mono text-[.92em]">import shiftlens</code> and <code className="font-mono text-[.92em]">shiftlens.auto()</code>, which track every OpenAI or Groq chat completion. Other clients call <code className="font-mono text-[.92em]">shiftlens.track(question, answer)</code> or send one HTTP request. Sending <code className="font-mono text-[.92em]">prompt_version</code> and <code className="font-mono text-[.92em]">model_version</code> lets it name the change instead of saying "something changed".</> },
  { q: "How many answers before it starts working?",
    a: <>Day-1 checks (empty answers, refusals, error text, off-topic answers) work from the first answer. Change detection needs 30 answers to learn what normal looks like, and Slack messages and investigations start once the bot is ready: the threshold is stable and traffic spans 2 hours. You can import past answers to skip the wait.</> },
  { q: "Does it detect hallucinations?",
    a: <>No. It notices when your bot's answers change compared with its own normal answers, and shows the answers that changed. A small sample of answers is also spot-checked against the question (and your documents, if you send them); those checks say "likely", never "wrong".</> },
  { q: "What does it cost?",
    a: <>Nothing. It runs on free tiers, with caps instead of bills: at most 20 investigations a day in total and 30 spot-checks per bot a day. The free server sleeps outside 09:00 to 21:00 IST, so the first request after that takes about a minute.</> },
  { q: "Where does my data go, and who can see it?",
    a: <>The answers you send are stored in ShiftLens's database (Supabase, Singapore) so an incident can show the exact answers, and the person who runs ShiftLens can technically read them. A bot's data is visible only to its account or to someone with its key. Investigations and spot-checks send some answers to Groq; the <a href="privacy/" className="text-acc underline underline-offset-4">privacy page</a> has the details.</> },
  { q: "What happens when it can't tell the cause?",
    a: <>The note says so: the cause is "unknown", and it still lists what changed, with the answers as evidence. The AI writing the note can lower the confidence the rules computed but never raise it, and claims it can't back with real evidence are dropped. If the AI provider is unavailable you get a rules-only note.</> },
  { q: "How is this different from tracing and eval tools?",
    a: <>Tracing tools record each call so you can inspect it; eval tools score answers against tests you write. ShiftLens learns what your bot's normal answers look like from live traffic and tells you when that changes, and why. It can run next to either.</> },
];

function Faq() {
  return (
    <Section id="faq" label="faq" title="Questions, answered.">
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
        <h2 id="close-h" className="m-0 max-w-[700px] font-disp text-[48px] leading-[1.08] font-semibold tracking-[-.035em] text-balance phone:text-[30px]">
          Catch the next prompt change <span className="text-acc">before your users do.</span>
        </h2>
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
          <p className="m-0 font-disp text-[20px] font-semibold tracking-[-.02em]">ShiftLens</p>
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
      <IncidentShot />
      <Scorecard />
      <YourData />
      <Faq />
      <Closing />
    </>
  );
}

export { Footer };
