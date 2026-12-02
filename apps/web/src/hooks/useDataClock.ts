import { useInspectionWallTime } from "./useInspection";
import { useEffect, useState } from "react";
import { useReplayState } from "./useReplay";
import { replayNowIso } from "../lib/replayView";

/** The data clock in ms (replay time in replay mode, wall time when live); null until known. */
export function useDataNow(): number | null {
  const q = useReplayState();
  const inspectionTime = useInspectionWallTime();
  const [wall, setWall] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setWall(Date.now()), 15_000);
    return () => clearInterval(id);
  }, []);
  const s = q.data;
  if (!s) return null;
  if (s.mode !== "replay") return wall;
  return Date.parse(replayNowIso(s, q.dataUpdatedAt, inspectionTime ?? wall));
}
