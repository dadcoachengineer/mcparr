import { Waypoints } from "lucide-react";
import type { ReactNode } from "react";

// MCParr's mark and name, in one place for the header and the login and setup panels. The mark is
// a stand-in from the Lucide set until MCParr has its own.
export function BrandMark({ size = 28 }: { size?: number }): ReactNode {
  return <Waypoints className="brand-mark" size={size} strokeWidth={2.25} aria-hidden />;
}

export function Brand({ size = 28 }: { size?: number }): ReactNode {
  return (
    <>
      <BrandMark size={size} />
      <span>MCParr</span>
    </>
  );
}
