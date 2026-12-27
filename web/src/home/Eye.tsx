/** The ShiftLens eye. Animated: the pupil looks left and right and the eye blinks (home.css). */
export function Eye({ size = 34, className = "" }: { size?: number; className?: string }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" aria-hidden="true" className={className}>
      <g className="eye">
        <path d="M2 12C5.5 5.6 18.5 5.6 22 12C18.5 18.4 5.5 18.4 2 12Z" fill="var(--term)" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />
        <g className="iris">
          <circle cx="12" cy="12" r="4" fill="var(--acc)" />
          <circle cx="12" cy="12" r="1.8" fill="var(--ink)" />
          <circle cx="10.7" cy="10.7" r=".85" fill="var(--term)" />
        </g>
      </g>
    </svg>
  );
}
