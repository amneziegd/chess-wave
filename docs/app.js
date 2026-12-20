import { Chess } from "https://esm.sh/chess.js@1.4.0";
import { BrowserEngine, cpToWinProb } from "./engine-bridge.js";

const BOT_MOVE_DELAY_MS = 100;
const ANIM_DURATION_MS = 120;
const DRAG_THRESHOLD_PX = 6;
const BOOK_MAX_PLY = 20;
const FILES = "abcdefgh";
const RANKS = "12345678";

const PIECE_GLYPHS = {
  wp: "♙", wn: "♘", wb: "♗", wr: "♖", wq: "♕", wk: "♔",
  bp: "♟", bn: "♞", bb: "♝", br: "♜", bq: "♛", bk: "♚",
};

const PROMOTION_PIECES = ["q", "r", "b", "n"];

const TAG_COLORS = {
  Book: "#a88b5a",
  Best: "#4ea8de",
  Great: "#5b8def",
  Good: "#9aa0a6",
  Miss: "#e65c5c",
  "?!": "#c9a227",
  "?": "#e07a16",
  "??": "#d92626",
};

const state = {
  history: [],
  viewIndex: 0,
  flipped: false,
  isLive: true,
  botEnabled: false,
  showEval: false,
  selected: null,
  pendingPromotion: null,
  rightClickStartSq: null,
  rightClickCancelled: false,
  dragOriginSq: null,
  dragPressPos: null,
  dragging: false,
  animHideSq: null,
  markedSquares: new Set(),
  fenEvals: new Map(),
  moveTags: new Map(),
  bookMap: {},
  generation: 0,
  botTimer: null,
  engine: null,
};

const el = {
  picker: document.getElementById("picker"),
  gameView: document.getElementById("game-view"),
  pgnInput: document.getElementById("pgn-input"),
  runPgn: document.getElementById("run-pgn"),
  pgnError: document.getElementById("pgn-error"),
  boardWrap: document.getElementById("board-wrap"),
  board: document.getElementById("board"),
  dragPiece: document.getElementById("drag-piece"),
  animPiece: document.getElementById("anim-piece"),
  moveLog: document.getElementById("move-log"),
  logHeader: document.getElementById("log-header"),
  topBar: document.getElementById("top-bar"),
  bottomBar: document.getElementById("bottom-bar"),
  endOverlay: document.getElementById("end-overlay"),
  endText: document.getElementById("end-text"),
  analyzeGameBtn: document.getElementById("analyze-game-btn"),
  status: document.getElementById("status"),
  botBtn: document.getElementById("bot-btn"),
  evalBtn: document.getElementById("eval-btn"),
  evalBar: document.getElementById("eval-bar"),
  evalFill: document.getElementById("eval-fill"),
  evalLabel: document.getElementById("eval-label"),
  promoMenu: createPromotionMenu(),
};

function createPromotionMenu() {
  const menu = document.createElement("div");
  menu.id = "promo-menu";
  menu.className = "hidden";
  menu.style.position = "absolute";
  menu.style.zIndex = "30";
  menu.style.display = "flex";
  menu.style.flexDirection = "column";
  menu.style.background = "#f7f6f2";
  menu.style.border = "2px solid #1f242d";
  menu.style.borderRadius = "6px";
  menu.style.overflow = "hidden";
  menu.style.boxShadow = "0 8px 24px rgba(0, 0, 0, 0.45)";
  return menu;
}

function attachPromotionMenu() {
  const host = el.boardWrap || el.board.parentElement || document.body;
  if (el.promoMenu.parentElement !== host) {
    host.appendChild(el.promoMenu);
  }
}

function initEngine() {
  try {
    state.engine = new BrowserEngine("./stockfish-lite-single.js");
  } catch {
    state.engine = null;
  }
}

async function loadOpeningBook() {
  try {
    const res = await fetch("./book.json");
    if (!res.ok) return;
    const data = await res.json();
    if (data && typeof data === "object") {
      state.bookMap = data;
    }
  } catch {
    state.bookMap = {};
  }
}

function isBookMove(fen, uci, ply) {
  if (ply > BOOK_MAX_PLY) return false;
  const key = fen.split(" ").slice(0, 4).join(" ");
  const moves = state.bookMap[key];
  return Array.isArray(moves) && moves.includes(uci);
}

function boardAtView(idx = state.viewIndex) {
  const b = new Chess();
  for (let i = 0; i < idx; i++) b.move(state.history[i].san);
  return b;
}

function playerColor() {
  return state.flipped ? "b" : "w";
}

function sqToCoords(sq) {
  const f = FILES.indexOf(sq[0]);
  const r = RANKS.indexOf(sq[1]);
  const col = state.flipped ? 7 - f : f;
  const row = state.flipped ? r : 7 - r;
  return { col, row };
}

function posToSq(clientX, clientY) {
  const rect = el.board.getBoundingClientRect();
  const sqSize = rect.width / 8;
  const col = Math.floor((clientX - rect.left) / sqSize);
  const row = Math.floor((clientY - rect.top) / sqSize);
  if (col < 0 || col > 7 || row < 0 || row > 7) return null;
  const f = state.flipped ? 7 - col : col;
  const r = state.flipped ? row : 7 - row;
  return FILES[f] + RANKS[r];
}

function isPromotionMove(board, fromSq, toSq) {
  const piece = board.get(fromSq);
  if (!piece || piece.type !== "p") return false;
  const targetRank = toSq[1];
  if (targetRank !== "1" && targetRank !== "8") return false;
  return board.moves({ square: fromSq, verbose: true }).some(
    (m) => m.to === toSq && Boolean(m.promotion)
  );
}

function hidePromotionMenu() {
  state.pendingPromotion = null;
  el.promoMenu.classList.add("hidden");
  el.promoMenu.innerHTML = "";
}

function openPromotionMenu(board, fromSq, toSq, animate) {
  attachPromotionMenu();
  const piece = board.get(fromSq);
  if (!piece) return;

  const hostRect = (el.boardWrap || el.board.parentElement).getBoundingClientRect();
  const boardRect = el.board.getBoundingClientRect();
  const sqSize = boardRect.width / 8;
  const { col } = sqToCoords(toSq);
  const atTop = (piece.color === "w" && !state.flipped) || (piece.color === "b" && state.flipped);
  const ordered = atTop ? PROMOTION_PIECES : [...PROMOTION_PIECES].reverse();

  state.selected = null;
  state.pendingPromotion = { from: fromSq, to: toSq, animate };

  el.promoMenu.innerHTML = "";
  el.promoMenu.style.width = `${sqSize}px`;
  el.promoMenu.style.left = `${boardRect.left - hostRect.left + col * sqSize}px`;
  el.promoMenu.style.top = `${boardRect.top - hostRect.top + (atTop ? 0 : sqSize * 4)}px`;

  for (const promo of ordered) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = PIECE_GLYPHS[piece.color + promo];
    btn.style.width = `${sqSize}px`;
    btn.style.height = `${sqSize}px`;
    btn.style.border = "none";
    btn.style.borderBottom = "1px solid #b58863";
    btn.style.background = "#f7f6f2";
    btn.style.color = "#141619";
    btn.style.fontSize = `${Math.max(20, Math.round(sqSize * 0.72))}px`;
    btn.style.lineHeight = "1";
    btn.style.cursor = "pointer";
    btn.addEventListener("pointerenter", () => {
      btn.style.background = "#dce9f8";
    });
    btn.addEventListener("pointerleave", () => {
      btn.style.background = "#f7f6f2";
    });
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const pending = state.pendingPromotion;
      hidePromotionMenu();
      if (!pending) return;
      commitMove({ from: pending.from, to: pending.to, promotion: promo }, true, pending.animate);
      render();
    });
    el.promoMenu.appendChild(btn);
  }

  el.promoMenu.classList.remove("hidden");
  render();
}

function classifyMove(mover, prevCp, afterCp, bestUci, uci, beforeFen, ply) {
  if (isBookMove(beforeFen, uci, ply)) return "Book";
  if (prevCp == null || afterCp == null) return "Good";
  const pBefore = cpToWinProb(mover === "w" ? prevCp : -prevCp);
  const pAfter = cpToWinProb(mover === "w" ? afterCp : -afterCp);
  const epLoss = pBefore - pAfter;
  const isBest = bestUci && uci === bestUci;

  if (epLoss >= 0.20) return "??";
  if (epLoss >= 0.10) return pBefore < 0.70 && epLoss >= 0.15 ? "Miss" : "?";
  if (epLoss >= 0.05) return "?!";
  if (isBest && ((pBefore < 0.35 && pAfter >= 0.50) || (pBefore <= 0.60 && pAfter >= 0.80))) return "Great";
  if (isBest && epLoss <= 0.02) return "Best";
  return "Good";
}

async function analyzePosition(fen, gen = state.generation) {
  if (!state.engine) return null;
  if (state.fenEvals.has(fen)) return state.fenEvals.get(fen);
  const res = await state.engine.evaluate(fen);
  if (gen !== state.generation) return null;
  state.fenEvals.set(fen, res);
  syncEvalBar(boardAtView().fen());
  return res;
}

function syncEvalBar(fen) {
  if (!state.showEval) return;
  const entry = state.fenEvals.get(fen);
  if (!entry) return;
  const topRatio = state.flipped ? 1 - entry.ratio : entry.ratio;
  el.evalFill.style.height = `${Math.round(topRatio * 100)}%`;
  el.evalLabel.textContent = entry.label;
}

function animateSlide(pieceCode, fromSq, toSq, onDone) {
  const rect = el.board.getBoundingClientRect();
  const sqSize = rect.width / 8;
  const start = sqToCoords(fromSq);
  const end = sqToCoords(toSq);

  state.animHideSq = toSq;
  render();

  el.animPiece.textContent = PIECE_GLYPHS[pieceCode];
  el.animPiece.style.transition = "none";
  el.animPiece.style.transform = `translate3d(${start.col * sqSize}px, ${start.row * sqSize}px, 0)`;
  el.animPiece.classList.remove("hidden");

  requestAnimationFrame(() => {
    el.animPiece.style.transition = `transform ${ANIM_DURATION_MS}ms cubic-bezier(0.22, 1, 0.36, 1)`;
    el.animPiece.style.transform = `translate3d(${end.col * sqSize}px, ${end.row * sqSize}px, 0)`;
  });

  setTimeout(() => {
    el.animPiece.classList.add("hidden");
    state.animHideSq = null;
    render();
    onDone?.();
  }, ANIM_DURATION_MS);
}

function scheduleBotAfterAnimation(fen, gen) {
  clearTimeout(state.botTimer);
  if (!state.isLive || !state.botEnabled || !state.engine) return;
  state.botTimer = setTimeout(async () => {
    if (gen !== state.generation) return;
    const view = boardAtView();
    if (view.fen() !== fen || view.isGameOver() || view.turn() === playerColor()) return;
    el.status.textContent = "Stockfish is thinking...";
    const res = await analyzePosition(fen, gen);
    if (!res?.bestUci || gen !== state.generation) return;
    const from = res.bestUci.slice(0, 2);
    const to = res.bestUci.slice(2, 4);
    const promotion = res.bestUci.length > 4 ? res.bestUci[4] : "q";
    commitMove({ from, to, promotion }, false, true);
  }, BOT_MOVE_DELAY_MS);
}

async function commitMove(moveObj, isUserMove, animate) {
  const beforeBoard = boardAtView();
  const beforeFen = beforeBoard.fen();
  const applied = beforeBoard.move(moveObj);
  if (!applied) return false;

  state.history = state.history.slice(0, state.viewIndex);
  state.history.push(applied);
  state.viewIndex = state.history.length;
  state.selected = null;
  state.markedSquares.clear();

  const ply = state.viewIndex;
  const afterFen = beforeBoard.fen();
  const gen = state.generation;
  const pieceCode = applied.color + applied.piece;
  const uci = `${applied.from}${applied.to}${applied.promotion || ""}`;

  if (!state.isLive && isBookMove(beforeFen, uci, ply)) {
    state.moveTags.set(ply, "Book");
  }

  const finishTurn = async () => {
    render();
    const [beforeEval, afterEval] = await Promise.all([
      analyzePosition(beforeFen, gen),
      analyzePosition(afterFen, gen),
    ]);
    if (gen !== state.generation) return;
    if (!state.isLive && beforeEval && afterEval) {
      const tag = classifyMove(
        applied.color,
        beforeEval.whiteCp,
        afterEval.whiteCp,
        beforeEval.bestUci,
        uci,
        beforeFen,
        ply
      );
      state.moveTags.set(ply, tag);
      render();
    }
    if (isUserMove && !beforeBoard.isGameOver()) {
      scheduleBotAfterAnimation(afterFen, gen);
    }
  };

  if (animate) {
    animateSlide(pieceCode, applied.from, applied.to, finishTurn);
  } else {
    render();
    finishTurn();
    if (isUserMove && !beforeBoard.isGameOver()) {
      scheduleBotAfterAnimation(afterFen, gen);
    }
  }
  return true;
}

function render() {
  const view = boardAtView();
  const ranks = state.flipped ? [0,1,2,3,4,5,6,7] : [7,6,5,4,3,2,1,0];
  const files = state.flipped ? [7,6,5,4,3,2,1,0] : [0,1,2,3,4,5,6,7];
  const lastMove = state.viewIndex > 0 ? state.history[state.viewIndex - 1] : null;

  el.board.innerHTML = "";
  for (const r of ranks) {
    for (const f of files) {
      const sq = FILES[f] + RANKS[r];
      const cell = document.createElement("div");
      cell.className = `sq ${(r + f) % 2 === 0 ? "dark" : "light"}`;
      if (state.selected === sq) cell.classList.add("selected");
      if (state.markedSquares.has(sq)) cell.classList.add("marked");

      const hidePiece = (state.dragging && state.dragOriginSq === sq) || state.animHideSq === sq;
      const piece = hidePiece ? null : view.get(sq);
      if (piece) cell.textContent = PIECE_GLYPHS[piece.color + piece.type];

      if (!state.isLive && lastMove && lastMove.to === sq) {
        const tag = state.moveTags.get(state.viewIndex);
        if (tag) {
          const badge = document.createElement("span");
          badge.className = "tag-badge";
          badge.textContent = tag;
          badge.style.background = TAG_COLORS[tag] || "#4ea8de";
          cell.appendChild(badge);
        }
      }
      el.board.appendChild(cell);
    }
  }

  el.moveLog.innerHTML = "";
  state.history.forEach((m, idx) => {
    const li = document.createElement("li");
    const tag = !state.isLive ? state.moveTags.get(idx + 1) : null;
    li.textContent = `${Math.floor(idx / 2) + 1}. ${m.color === "w" ? "W" : "B"} ${m.san}${tag ? ` [${tag}]` : ""}`;
    if (tag) li.style.color = TAG_COLORS[tag] || "#f3f4f6";
    if (idx + 1 === state.viewIndex) li.classList.add("active");
    li.addEventListener("click", () => {
      hidePromotionMenu();
      state.viewIndex = idx + 1;
      state.selected = null;
      render();
      syncEvalBar(boardAtView().fen());
    });
    el.moveLog.appendChild(li);
  });

  const over = view.isGameOver();
  el.endOverlay.classList.toggle("hidden", !over || !state.isLive);
  if (over) {
    el.endText.textContent = view.isCheckmate()
      ? `Checkmate — ${view.turn() === "w" ? "Black" : "White"} wins`
      : "Draw";
  }

  el.topBar.innerHTML = `<span>${state.flipped ? "White" : "Black"}</span><span></span>`;
  el.bottomBar.innerHTML = `<span>${state.flipped ? "Black" : "White"}</span><span></span>`;
  syncEvalBar(view.fen());
}

el.board.addEventListener("contextmenu", (e) => e.preventDefault());

el.board.addEventListener("mousedown", (e) => {
  if (state.pendingPromotion) {
    hidePromotionMenu();
    render();
    return;
  }

  const sq = posToSq(e.clientX, e.clientY);
  if (!sq) return;

  if (e.button === 2) {
    state.dragOriginSq = null;
    state.dragging = false;
    el.dragPiece.classList.add("hidden");
    if (state.selected !== null) {
      state.selected = null;
      state.rightClickStartSq = null;
      state.rightClickCancelled = true;
      render();
    } else {
      state.rightClickStartSq = sq;
      state.rightClickCancelled = false;
    }
    return;
  }

  if (e.button !== 0) return;
  state.rightClickCancelled = false;
  if (state.markedSquares.size) {
    state.markedSquares.clear();
    render();
  }

  const view = boardAtView();
  if (view.isGameOver()) return;

  if (state.selected && state.selected !== sq) {
    if (isPromotionMove(view, state.selected, sq)) {
      openPromotionMenu(view, state.selected, sq, true);
      return;
    }
    if (commitMove({ from: state.selected, to: sq, promotion: "q" }, true, true)) return;
  }

  const piece = view.get(sq);
  if (piece && piece.color === view.turn()) {
    state.selected = sq;
    state.dragOriginSq = sq;
    state.dragPressPos = { x: e.clientX, y: e.clientY };
    state.dragging = false;
    render();
  } else {
    state.selected = null;
    render();
  }
});

window.addEventListener("mousemove", (e) => {
  if (state.pendingPromotion || !state.dragOriginSq || !state.dragPressPos) return;
  const dist = Math.hypot(e.clientX - state.dragPressPos.x, e.clientY - state.dragPressPos.y);
  if (!state.dragging && dist < DRAG_THRESHOLD_PX) return;

  const piece = boardAtView().get(state.dragOriginSq);
  if (!piece) return;
  state.dragging = true;
  render();

  const rect = el.board.getBoundingClientRect();
  const sqSize = rect.width / 8;
  el.dragPiece.textContent = PIECE_GLYPHS[piece.color + piece.type];
  el.dragPiece.style.transform = `translate3d(${e.clientX - rect.left - sqSize / 2}px, ${e.clientY - rect.top - sqSize / 2}px, 0)`;
  el.dragPiece.classList.remove("hidden");
});

window.addEventListener("mouseup", (e) => {
  if (e.button === 2) {
    if (state.rightClickCancelled) {
      state.rightClickCancelled = false;
      state.rightClickStartSq = null;
      return;
    }
    if (state.rightClickStartSq) {
      const endSq = posToSq(e.clientX, e.clientY);
      const target = endSq || state.rightClickStartSq;
      if (state.markedSquares.has(target)) state.markedSquares.delete(target);
      else state.markedSquares.add(target);
      state.rightClickStartSq = null;
      render();
    }
    return;
  }

  if (e.button === 0 && state.dragOriginSq) {
    const origin = state.dragOriginSq;
    const wasDragging = state.dragging;
    state.dragOriginSq = null;
    state.dragPressPos = null;
    state.dragging = false;
    el.dragPiece.classList.add("hidden");

    if (wasDragging && !state.pendingPromotion) {
      const dest = posToSq(e.clientX, e.clientY);
      if (dest && dest !== origin) {
        const view = boardAtView();
        if (isPromotionMove(view, origin, dest)) {
          openPromotionMenu(view, origin, dest, false);
          return;
        }
        if (commitMove({ from: origin, to: dest, promotion: "q" }, true, false)) {
          return;
        }
      }
    }
    render();
  }
});

async function startGame(flipped, moves = [], isLive = true) {
  clearTimeout(state.botTimer);
  hidePromotionMenu();
  state.generation += 1;
  const gen = state.generation;

  const loader = new Chess();
  state.history = [];
  state.moveTags.clear();
  for (const m of moves) {
    const applied = loader.move(m);
    if (!applied) break;
    state.history.push(applied);
  }

  state.viewIndex = isLive ? state.history.length : 0;
  state.flipped = flipped;
  state.isLive = isLive;
  state.selected = null;
  state.markedSquares.clear();

  el.logHeader.textContent = isLive ? "Moves" : "Move Quality";
  el.picker.classList.add("hidden");
  el.gameView.classList.remove("hidden");
  render();

  const startFen = boardAtView().fen();
  await analyzePosition(startFen, gen);
  if (!isLive && state.history.length) {
    el.status.textContent = `Analyzing game (${state.history.length} moves)...`;
    for (let i = 0; i < state.history.length; i++) {
      if (gen !== state.generation) return;
      const beforeFen = boardAtView(i).fen();
      const afterFen = boardAtView(i + 1).fen();
      const m = state.history[i];
      const uci = `${m.from}${m.to}${m.promotion || ""}`;
      const ply = i + 1;

      if (isBookMove(beforeFen, uci, ply)) {
        state.moveTags.set(ply, "Book");
        render();
        continue;
      }

      const [bEval, aEval] = await Promise.all([
        analyzePosition(beforeFen, gen),
        analyzePosition(afterFen, gen),
      ]);
      if (bEval && aEval) {
        state.moveTags.set(ply, classifyMove(m.color, bEval.whiteCp, aEval.whiteCp, bEval.bestUci, uci, beforeFen, ply));
      }
      render();
    }
    el.status.textContent = "Analysis complete";
  } else if (isLive && state.botEnabled && boardAtView().turn() !== playerColor()) {
    scheduleBotAfterAnimation(startFen, gen);
  }
}

document.getElementById("play-white").addEventListener("click", () => startGame(false, [], true));
document.getElementById("play-black").addEventListener("click", () => startGame(true, [], true));
document.getElementById("toggle-pgn").addEventListener("click", () => {
  el.pgnInput.classList.toggle("hidden");
  el.runPgn.classList.toggle("hidden");
});

el.runPgn.addEventListener("click", () => {
  const parser = new Chess();
  try {
    parser.loadPgn(el.pgnInput.value.trim());
    const verbose = parser.history({ verbose: true });
    if (!verbose.length) throw new Error("Empty");
    el.pgnError.classList.add("hidden");
    startGame(false, verbose.map((m) => m.san), false);
  } catch {
    el.pgnError.textContent = "Could not parse any legal moves from that PGN.";
    el.pgnError.classList.remove("hidden");
  }
});

el.analyzeGameBtn.addEventListener("click", () => {
  startGame(false, state.history.map((m) => m.san), false);
});

el.botBtn.addEventListener("click", () => {
  state.botEnabled = !state.botEnabled;
  el.botBtn.textContent = `Bot: ${state.botEnabled ? "ON" : "OFF"}`;
  if (state.botEnabled) {
    const view = boardAtView();
    if (!view.isGameOver() && view.turn() !== playerColor()) {
      scheduleBotAfterAnimation(view.fen(), state.generation);
    }
  } else {
    clearTimeout(state.botTimer);
  }
});

el.evalBtn.addEventListener("click", () => {
  state.showEval = !state.showEval;
  el.evalBtn.textContent = `Eval Bar: ${state.showEval ? "ON" : "OFF"}`;
  el.evalBar.classList.toggle("hidden", !state.showEval);
  if (state.showEval) analyzePosition(boardAtView().fen(), state.generation);
});

document.getElementById("menu-btn").addEventListener("click", () => {
  clearTimeout(state.botTimer);
  hidePromotionMenu();
  state.generation += 1;
  el.gameView.classList.add("hidden");
  el.picker.classList.remove("hidden");
});

initEngine();
loadOpeningBook();