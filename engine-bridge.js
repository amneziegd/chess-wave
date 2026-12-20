export class BrowserEngine {
  constructor(workerUrl = "./stockfish-lite-single.js") {
    this.worker = new Worker(workerUrl);
    this.ready = false;
    this.queue = Promise.resolve();
    this._handlers = new Set();
    this.worker.onmessage = (e) => {
      const line = typeof e.data === "string" ? e.data : e.data?.data;
      if (!line) return;
      if (line === "uciok") this.ready = true;
      for (const fn of this._handlers) fn(line);
    };
    this.worker.postMessage("uci");
  }

  evaluate(fen, { depth = 12, movetime = 80 } = {}) {
    this.queue = this.queue.then(() => new Promise((resolve) => {
      let whiteCp = 0;
      let ratio = 0.5;
      let label = "0.0";
      let bestUci = null;
      const turn = fen.split(" ")[1];

      const onLine = (line) => {
        if (line.startsWith("info ") && line.includes(" score ")) {
          const pvMatch = line.match(/\bpv\s+([a-h][1-8][a-h][1-8][qrbn]?)/);
          if (pvMatch) bestUci = pvMatch[1];

          const mateMatch = line.match(/\bscore mate (-?\d+)/);
          const cpMatch = line.match(/\bscore cp (-?\d+)/);
          if (mateMatch) {
            const mateSide = Number(mateMatch[1]);
            const mateWhite = turn === "w" ? mateSide : -mateSide;
            whiteCp = mateWhite > 0 ? 100000 : -100000;
            ratio = mateWhite > 0 ? 1 : 0;
            label = mateWhite > 0 ? `M${Math.abs(mateWhite)}` : `-M${Math.abs(mateWhite)}`;
          } else if (cpMatch) {
            const cpSide = Number(cpMatch[1]);
            whiteCp = turn === "w" ? cpSide : -cpSide;
            ratio = 0.5 + 0.5 * (whiteCp / (Math.abs(whiteCp) + 400));
            label = `${whiteCp >= 0 ? "+" : ""}${(whiteCp / 100).toFixed(1)}`;
          }
        } else if (line.startsWith("bestmove ")) {
          this._handlers.delete(onLine);
          const move = line.split(/\s+/)[1];
          resolve({
            fen,
            ratio,
            label,
            whiteCp,
            bestUci: bestUci || (move && move !== "(none)" ? move : null),
          });
        }
      };

      this._handlers.add(onLine);
      this.worker.postMessage("stop");
      this.worker.postMessage(`position fen ${fen}`);
      this.worker.postMessage(`go depth ${depth} movetime ${movetime}`);
    }));
    return this.queue;
  }
}

export function cpToWinProb(whiteCp) {
  if (whiteCp >= 90000) return 1;
  if (whiteCp <= -90000) return 0;
  return 1 / (1 + Math.exp(-0.00368208 * whiteCp));
}