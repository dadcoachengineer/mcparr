import { useEffect, useState } from "react";

import { kinds } from "./api";

// The apps' proper names ("Calibre-Web", "Uptime Kuma"), from the server's one list (#463): it is
// asked once per page load, and a kind it does not know shows as its own word.
let loaded: Promise<ReadonlyMap<string, string>> | null = null;

function names(): Promise<ReadonlyMap<string, string>> {
  loaded ??= kinds()
    .then((list) => new Map(list.map((kind) => [kind.name, kind.title])))
    .catch(() => {
      loaded = null;
      return new Map<string, string>();
    });
  return loaded;
}

export function useAppNames(): (kind: string) => string {
  const [map, setMap] = useState<ReadonlyMap<string, string>>(new Map());
  useEffect(() => {
    let current = true;
    void names().then((found) => {
      if (current) {
        setMap(found);
      }
    });
    return () => {
      current = false;
    };
  }, []);
  return (kind: string): string => map.get(kind) ?? kind;
}
