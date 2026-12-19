import { DemoPanel } from "./DemoPanel";
import { Header } from "./Header";
import { InstallBox } from "./InstallBox";
import { LINKS } from "./links";

/** Dot field fading behind the headline, soft glows and thin lens rings. Pure CSS. */
function Background() {
  return (
    <div className="pointer-events-none absolute inset-0 z-0 overflow-hidden" aria-hidden="true">
      <div className="dots absolute inset-0" />
      <div className="blob" style={{ width: 520, height: 520, left: -160, top: 300, background: "var(--blob1)" }} />
      <div className="blob" style={{ width: 560, height: 560, right: -180, top: -200, background: "var(--blob2)" }} />
      <div className="blob" style={{ width: 380, height: 380, right: 40, bottom: -220, background: "var(--blob1)" }} />
      <div className="ring" style={{ width: 620, height: 620, right: -250, top: 150 }} />
      <div className="ring" style={{ width: 440, height: 440, right: -160, top: 240 }} />
      <div className="ring" style={{ width: 520, height: 520, left: -300, top: -160 }} />
    </div>
  );
}

export function Hero() {
  return (
    <div className="relative flex max-h-[980px] min-h-screen flex-col overflow-hidden px-[72px] pb-10 phone:max-h-none phone:px-5 phone:pb-7">
      <Background />
      <Header />
      <main id="main" className="relative z-1 flex min-h-0 flex-1 flex-col items-center gap-[22px] pt-[34px] text-center phone:gap-3.5 phone:pt-3.5">
        <h1 className="m-0 max-w-[960px] font-disp text-[80px] leading-[1.04] font-semibold tracking-[-.045em] text-balance phone:text-[38px] phone:leading-[1.06]">
          Stop shipping <span className="text-acc">silent regressions.</span>
        </h1>
        <p className="m-0 max-w-[610px] text-[20px] leading-[1.5] text-balance text-mut phone:max-w-[320px] phone:text-[16px]">
          <span className="phone:hidden">Know when a prompt or model change shifts your chatbot's answers, with the answers that prove it.</span>
          <span className="hidden phone:inline">Know when a prompt or model change shifts your chatbot's answers, with proof.</span>
        </p>
        <div className="mt-1 flex items-center gap-3 phone:mt-2 phone:w-full phone:flex-col phone:items-stretch phone:gap-2.5">
          <a href={LINKS.demo}
            className="flex h-[54px] items-center gap-2.5 rounded-full bg-ink px-[26px] text-[16px] font-semibold text-bg hover:text-bg hover:opacity-90 phone:h-[52px] phone:justify-center">
            See the live demo
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path d="M5 12h14M13 6l6 6-6 6" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </a>
          <InstallBox />
        </div>
        <DemoPanel />
      </main>
    </div>
  );
}

export function Home() {
  return (
    <>
      <a href="#main" className="sr-only focus:not-sr-only focus:absolute focus:top-3 focus:left-3 focus:z-20 focus:rounded-full focus:bg-card focus:px-4 focus:py-2">Skip to content</a>
      <Hero />
      <section className="px-5 py-16 text-center text-mut">
        <p className="mx-auto max-w-[610px]">Preview of the first screen. The rest of the page comes after your feedback.</p>
      </section>
    </>
  );
}
