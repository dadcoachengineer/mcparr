import type { ReactNode } from "react";

// MCParr's mark: three services joined at one point, the stack read through one server. It is
// MCParr's own drawing. The circle takes the brand colour from the stylesheet; ui/public/favicon.svg
// is the same mark in a fixed colour.
export function BrandMark({ size = 28 }: { size?: number }): ReactNode {
  return (
    <svg className="brand-mark" width={size} height={size} viewBox="0 0 32 32" aria-hidden>
      <circle cx="16" cy="16" r="15" fill="currentColor" />
      <path
        d="M9 10L16 18L23 10M16 18v6"
        stroke="#ffffff"
        strokeWidth="2.4"
        fill="none"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <circle cx="9" cy="10" r="2.8" fill="#ffffff" />
      <circle cx="23" cy="10" r="2.8" fill="#ffffff" />
      <circle cx="16" cy="24" r="2.8" fill="#ffffff" />
      <circle cx="16" cy="18" r="2" fill="currentColor" stroke="#ffffff" strokeWidth="1.8" />
    </svg>
  );
}

export function Brand({ size = 28 }: { size?: number }): ReactNode {
  return (
    <>
      <BrandMark size={size} />
      <span>MCParr</span>
    </>
  );
}
