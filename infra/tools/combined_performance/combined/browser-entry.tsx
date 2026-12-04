import { createRoot } from "react-dom/client";
import { JeyukLiveProcess } from "./JeyukLiveProcess";

const trial = window as Window & { fixtureJob?: string };
const job = trial.fixtureJob;
const root = document.getElementById("root");
if (!job || !root) throw new Error("A reviewed synthetic job is required");
createRoot(root).render(<JeyukLiveProcess jobId={job} knownVersion={1} refreshDisabled={true} onRefresh={() => {}} />);
