import io
import math
import os
import sys
import threading
import xml.etree.ElementTree as ET
import chess
import chess.engine
import chess.pgn
import chess.polyglot
import chess.svg
from PyQt6.QtCore import QByteArray, QPointF, QThread, QTimer, Qt, QVariantAnimation, pyqtSignal
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtSvgWidgets import QSvgWidget
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

STOCKFISH_PATH = r"E:\things\code\python chrss\stockfish\stockfish-windows-x86-64-universal.exe"
STOCKFISH_THREADS = max(1, min(4, (os.cpu_count() or 2) // 2))
STOCKFISH_HASH_MB = 64
SIM_THREADS = 2
BOT_MOVE_DELAY_MS = 300

BOOK_CANDIDATES = [
    r"E:\things\code\python chrss\book.bin",
    r"E:\things\code\python chrss\gm2001.bin",
    r"E:\things\code\python chrss\performance.bin",
    r"E:\things\code\python chrss\komodo.bin",
]

STOCKFISH_CANDIDATES = [
    STOCKFISH_PATH,
    r"E:\things\code\python chrss\stockfish.exe",
    r"C:\stockfish\stockfish.exe",
    r"C:\Program Files\Stockfish\stockfish.exe",
]

PIECE_VALUES = {
    chess.PAWN: 100,
    chess.KNIGHT: 320,
    chess.BISHOP: 330,
    chess.ROOK: 500,
    chess.QUEEN: 900,
}

MATERIAL_POINTS = {
    chess.PAWN: 1,
    chess.KNIGHT: 3,
    chess.BISHOP: 3,
    chess.ROOK: 5,
    chess.QUEEN: 9,
}

TAG_COLORS = {
    "Book": "#a88b5a",
    "Best": "#4ea8de",
    "Great": "#5b8def",
    "Good": "#9aa0a6",
    "Miss": "#e65c5c",
    "?!": "#c9a227",
    "?": "#e07a16",
    "??": "#d92626",
}

TAG_ICONS = {
    "Book": "B",
    "Best": "★",
    "Great": "!",
    "Good": "✓",
    "Miss": "M",
    "?!": "?!",
    "?": "?",
    "??": "??",
}


def find_stockfish(explicit_path: str | None = None) -> str | None:
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path
    for name in ("stockfish", "stockfish.exe"):
        for root_dir in os.environ.get("PATH", "").split(os.pathsep):
            candidate = os.path.join(root_dir.strip('"'), name)
            if os.path.isfile(candidate):
                return candidate
    for path in STOCKFISH_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def find_book(explicit_path: str | None = None) -> str | None:
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path
    for path in BOOK_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def material_cp(board: chess.Board, color: chess.Color) -> int:
    return sum(len(board.pieces(pt, color)) * val for pt, val in PIECE_VALUES.items())


def material_points(board: chess.Board, color: chess.Color) -> int:
    return sum(len(board.pieces(pt, color)) * val for pt, val in MATERIAL_POINTS.items())


def format_material_advantage(board: chess.Board, color: chess.Color) -> str:
    diff = material_points(board, color) - material_points(board, not color)
    return f"{diff:+d}" if diff != 0 else "0"


def material_eval(board: chess.Board) -> tuple[float, str, int]:
    cp = material_cp(board, chess.WHITE) - material_cp(board, chess.BLACK)
    ratio = 0.5 + 0.5 * (cp / (abs(cp) + 400.0))
    return ratio, f"{cp / 100:+.1f}*", cp


def cp_to_win_prob(white_cp: int) -> float:
    if white_cp >= 90000:
        return 1.0
    if white_cp <= -90000:
        return 0.0
    return 1.0 / (1.0 + math.exp(-0.00368208 * white_cp))


def format_game_over_text(board: chess.Board) -> str:
    if board.is_checkmate():
        winner = "Black" if board.turn == chess.WHITE else "White"
        return f"Checkmate — {winner} wins"
    outcome = board.outcome(claim_draw=True)
    if outcome is not None:
        reason = outcome.termination.name.replace("_", " ").lower()
        return f"Draw — {reason}"
    return "Game over"


class EngineWorker(QThread):
    # fen, ratio, label, white_cp, best_uci_or_None, best_white_cp, is_engine
    eval_ready = pyqtSignal(str, float, str, int, object, int, bool)
    # sim_gen, base_fen, uci_move, fen_after, ratio, label, cp, ply_played
    sim_step = pyqtSignal(int, str, str, str, float, str, int, int)
    # sim_gen, base_fen, outcome_text, final_fen, final_ratio, final_label, final_cp
    sim_finished = pyqtSignal(int, str, str, str, float, str, int)

    def __init__(
        self,
        stockfish_path: str | None,
        threads: int = STOCKFISH_THREADS,
        hash_mb: int = STOCKFISH_HASH_MB,
    ):
        super().__init__()
        self.stockfish_path = stockfish_path
        self.threads = max(1, threads)
        self.hash_mb = max(16, hash_mb)
        self._lock = threading.Lock()
        self._queue: list[str] = []
        # (sim_gen, fen, max_plies, step_delay_ms)
        self._sim_request: tuple[int, str, int, int] | None = None
        self._sim_gen = 0
        self._stop = False
        self._engine = None
        self._active_threads: int | None = None

    def _configure_engine(self, threads: int | None = None, hash_mb: int | None = None):
        if self._engine is None:
            return
        cfg: dict[str, int] = {}
        if threads is not None:
            t = max(1, threads)
            if self._active_threads != t:
                cfg["Threads"] = t
        if hash_mb is not None:
            cfg["Hash"] = max(16, hash_mb)
        if not cfg:
            return
        try:
            self._engine.configure(cfg)
            if "Threads" in cfg:
                self._active_threads = cfg["Threads"]
        except Exception as exc:
            print(f"[EngineWorker] Failed to configure {cfg}: {exc}")

    def analyze_fen(self, fen: str):
        with self._lock:
            if self._queue and self._queue[-1] == fen:
                return
            if len(self._queue) > 200:
                self._queue = self._queue[-200:]
            self._queue.append(fen)
        if not self.isRunning():
            self.start()

    def analyze_queue(self, fens: list[str]):
        seen: set[str] = set()
        deduped: list[str] = []
        for f in fens:
            if f not in seen:
                seen.add(f)
                deduped.append(f)
        with self._lock:
            self._queue = deduped
        if not self.isRunning():
            self.start()

    def simulate_perfect(self, fen: str, max_plies: int = 200, step_delay_ms: int = 45) -> int:
        with self._lock:
            self._sim_gen += 1
            gen = self._sim_gen
            self._sim_request = (gen, fen, max_plies, step_delay_ms)
        if not self.isRunning():
            self.start()
        return gen

    def cancel_simulation(self) -> int:
        with self._lock:
            self._sim_request = None
            self._sim_gen += 1
            return self._sim_gen

    def stop(self):
        with self._lock:
            self._sim_request = None
            self._sim_gen += 1
            self._stop = True
        if self.isRunning():
            self.wait(3000)

    def _is_sim_cancelled(self, gen: int) -> bool:
        with self._lock:
            if self._stop:
                return True
            return self._sim_request is None or self._sim_request[0] != gen

    def _score_board(
        self,
        board: chess.Board,
        depth: int = 12,
        time_limit: float = 0.08,
    ) -> tuple[float, str, int, str | None]:
        if board.is_checkmate():
            white_wins = board.turn == chess.BLACK
            cp = 100000 if white_wins else -100000
            return (1.0 if white_wins else 0.0), "M0", cp, None
        if board.is_stalemate() or board.is_insufficient_material():
            return 0.5, "0.0", 0, None
        if self._engine is not None:
            info = self._engine.analyse(board, chess.engine.Limit(depth=depth, time=time_limit))
            score = info["score"].white()
            if score.is_mate():
                mate_in = score.mate() or 0
                ratio = 1.0 if mate_in > 0 else 0.0
                cp = 100000 if mate_in > 0 else -100000
                text = f"M{abs(mate_in)}" if mate_in > 0 else f"-M{abs(mate_in)}"
            else:
                cp = score.score(mate_score=100000) or 0
                ratio = 0.5 + 0.5 * (cp / (abs(cp) + 400.0))
                text = f"{cp / 100:+.1f}"
            pv = info.get("pv")
            best_uci = pv[0].uci() if pv else None
            return ratio, text, cp, best_uci
        ratio, text, cp = material_eval(board)
        return ratio, text, cp, None

    def _run_simulation(self, gen: int, start_fen: str, max_plies: int, step_delay_ms: int):
        board = chess.Board(start_fen)
        ratio, text, cp = 0.5, "0.0", 0
        plies_played = 0
        self._configure_engine(threads=SIM_THREADS)

        try:
            for _ in range(max_plies):
                if self._is_sim_cancelled(gen):
                    return
                if board.is_game_over(claim_draw=True):
                    break
                ratio, text, cp, best_uci = self._score_board(board, depth=10, time_limit=0.03)
                if not best_uci:
                    break
                try:
                    move = chess.Move.from_uci(best_uci)
                except ValueError:
                    break
                if move not in board.legal_moves:
                    break
                board.push(move)
                plies_played += 1
                if self._is_sim_cancelled(gen):
                    return
                self.sim_step.emit(gen, start_fen, best_uci, board.fen(), ratio, text, cp, plies_played)
                if step_delay_ms > 0:
                    self.msleep(step_delay_ms)

            if self._is_sim_cancelled(gen):
                return

            with self._lock:
                if self._sim_request is not None and self._sim_request[0] == gen:
                    self._sim_request = None

            ratio, text, cp, _ = self._score_board(board, depth=12, time_limit=0.06)
            outcome = board.outcome(claim_draw=True)
            if outcome is not None:
                if outcome.winner == chess.WHITE:
                    result_text = f"Perfect play: White wins ({outcome.termination.name.replace('_', ' ').lower()})"
                elif outcome.winner == chess.BLACK:
                    result_text = f"Perfect play: Black wins ({outcome.termination.name.replace('_', ' ').lower()})"
                else:
                    result_text = f"Perfect play: Draw ({outcome.termination.name.replace('_', ' ').lower()})"
            else:
                if cp >= 50000:
                    result_text = f"Perfect play ({plies_played} plies): White winning ({text})"
                elif cp <= -50000:
                    result_text = f"Perfect play ({plies_played} plies): Black winning ({text})"
                else:
                    result_text = f"Perfect play ({plies_played} plies): Drawish/unclear ({text})"

            if not self._stop:
                self.sim_finished.emit(gen, start_fen, result_text, board.fen(), ratio, text, cp)
        finally:
            with self._lock:
                still_superseded = self._sim_request is not None and self._sim_request[0] != gen
            if not still_superseded and not self._stop:
                self._configure_engine(threads=self.threads)

    def run(self):
        engine_ok = False
        try:
            if self.stockfish_path:
                try:
                    self._engine = chess.engine.SimpleEngine.popen_uci(self.stockfish_path)
                    self._configure_engine(threads=self.threads, hash_mb=self.hash_mb)
                    engine_ok = True
                except Exception as exc:
                    print(f"[EngineWorker] Failed to start Stockfish: {exc}")

            while True:
                with self._lock:
                    if self._stop:
                        break
                    sim_req = self._sim_request
                    fen = self._queue.pop(0) if (sim_req is None and self._queue) else None

                if sim_req is not None:
                    gen, sim_fen, max_plies, step_delay_ms = sim_req
                    self._run_simulation(gen, sim_fen, max_plies, step_delay_ms)
                    continue

                if fen is None:
                    self.msleep(25)
                    continue

                board = chess.Board(fen)
                ratio, text, cp, best_uci = self._score_board(board)
                if self._stop:
                    break
                self.eval_ready.emit(fen, ratio, text, cp, best_uci, cp, engine_ok)
        finally:
            if self._engine is not None:
                try:
                    self._engine.quit()
                except Exception:
                    pass
                self._engine = None


class EvalBar(QWidget):
    def __init__(self, flipped=False, width=42, height=480):
        super().__init__()
        self.flipped = flipped
        self.white_ratio = 0.5
        self.label = "0.0"
        self.blunder_tag = ""
        self.setFixedSize(width, height)

    def set_eval(self, white_ratio: float, label: str, blunder_tag: str = ""):
        self.white_ratio = max(0.0, min(1.0, white_ratio))
        self.label = label
        self.blunder_tag = blunder_tag
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        w, h = self.width(), self.height()

        top_ratio = (1.0 - self.white_ratio) if self.flipped else self.white_ratio
        top_color = QColor("#222222") if self.flipped else QColor("#f3f3f3")
        bot_color = QColor("#f3f3f3") if self.flipped else QColor("#222222")

        top_h = int(h * top_ratio)
        painter.fillRect(0, 0, w, top_h, top_color)
        painter.fillRect(0, top_h, w, h - top_h, bot_color)

        border_color = QColor("#ff2a2a") if self.blunder_tag else QColor("#888888")
        painter.setPen(border_color)
        painter.drawRect(0, 0, w - 1, h - 1)

        text_color = QColor("#f3f3f3") if top_ratio < 0.5 else QColor("#222222")
        painter.setPen(text_color)
        painter.drawText(0, 4, w, 20, Qt.AlignmentFlag.AlignCenter, self.label)

        if self.blunder_tag:
            painter.fillRect(0, h // 2 - 14, w, 28, QColor("#d92626"))
            painter.setPen(QColor("#ffffff"))
            painter.drawText(0, h // 2 - 14, w, 28, Qt.AlignmentFlag.AlignCenter, "BL!")
        painter.end()


def _square_coords_svg(sq: chess.Square, flipped: bool) -> tuple[float, float, float]:
    file = chess.square_file(sq)
    rank = chess.square_rank(sq)
    col = (7 - file) if flipped else file
    row = rank if flipped else (7 - rank)
    margin = 15.0
    sq_size = 45.0
    return margin + col * sq_size, margin + row * sq_size, sq_size


def _square_center_svg(sq: chess.Square, flipped: bool) -> tuple[float, float]:
    x, y, sq_size = _square_coords_svg(sq, flipped)
    return x + 0.5 * sq_size, y + 0.5 * sq_size


def render_svg_with_coords_and_arrows(
    svg: str,
    arrows: list[tuple[chess.Square, chess.Square]],
    flipped: bool,
    badge: tuple[chess.Square, str] | None = None,
    color: str = "#15781B",
    opacity: str = "0.82",
) -> str:
    svg_ns = "http://www.w3.org/2000/svg"
    ET.register_namespace("", svg_ns)
    root = ET.fromstring(svg)
    ns = {"svg": svg_ns}

    for text_el in list(root.findall(".//svg:text", ns)):
        x = float(text_el.attrib.get("x", 0))
        y = float(text_el.attrib.get("y", 0))
        if y < 15 or x > 375:
            parent = next((p for p in root.iter() if text_el in list(p)), None)
            if parent is not None:
                parent.remove(text_el)

    if arrows:
        group = ET.SubElement(
            root,
            f"{{{svg_ns}}}g",
            {"opacity": opacity, "stroke-linecap": "round", "stroke-linejoin": "round"},
        )
        shaft_width = 5.5
        head_len = 13.5
        head_half_width = 8.5

        for tail_sq, head_sq in arrows:
            x1, y1 = _square_center_svg(tail_sq, flipped)
            x2, y2 = _square_center_svg(head_sq, flipped)
            dx = x2 - x1
            dy = y2 - y1
            length = math.hypot(dx, dy)
            if length < 1e-6:
                continue

            ux, uy = dx / length, dy / length
            px, py = -uy, ux

            sx = x1 + ux * 4.0
            sy = y1 + uy * 4.0
            tip_x = x2 - ux * 2.0
            tip_y = y2 - uy * 2.0
            base_x = tip_x - ux * head_len
            base_y = tip_y - uy * head_len

            ET.SubElement(
                group,
                f"{{{svg_ns}}}line",
                {
                    "x1": f"{sx:.2f}",
                    "y1": f"{sy:.2f}",
                    "x2": f"{base_x:.2f}",
                    "y2": f"{base_y:.2f}",
                    "stroke": color,
                    "stroke-width": f"{shaft_width:.2f}",
                },
            )

            left_x = base_x + px * head_half_width
            left_y = base_y + py * head_half_width
            right_x = base_x - px * head_half_width
            right_y = base_y - py * head_half_width
            points = f"{tip_x:.2f},{tip_y:.2f} {left_x:.2f},{left_y:.2f} {right_x:.2f},{right_y:.2f}"

            ET.SubElement(
                group,
                f"{{{svg_ns}}}polygon",
                {
                    "points": points,
                    "fill": color,
                },
            )

    if badge is not None:
        sq, tag = badge
        sq_x, sq_y, _ = _square_coords_svg(sq, flipped)
        icon = TAG_ICONS.get(tag, tag)
        bg = TAG_COLORS.get(tag, "#4ea8de")
        cx = sq_x + 9.0
        cy = sq_y + 9.0
        radius = 8.2 if len(icon) <= 2 else 10.5

        badge_group = ET.SubElement(root, f"{{{svg_ns}}}g")
        ET.SubElement(
            badge_group,
            f"{{{svg_ns}}}circle",
            {
                "cx": f"{cx:.2f}",
                "cy": f"{cy:.2f}",
                "r": f"{radius:.2f}",
                "fill": bg,
                "stroke": "#141414",
                "stroke-width": "1.2",
            },
        )
        text_el = ET.SubElement(
            badge_group,
            f"{{{svg_ns}}}text",
            {
                "x": f"{cx:.2f}",
                "y": f"{cy + 3.4:.2f}",
                "text-anchor": "middle",
                "fill": "#ffffff",
                "font-size": "9.5" if len(icon) <= 2 else "7.5",
                "font-weight": "bold",
                "font-family": "Arial, sans-serif",
            },
        )
        text_el.text = icon

    return ET.tostring(root, encoding="unicode")


class ChessWidget(QSvgWidget):
    position_changed = pyqtSignal(str, object, object, int, object, object, object, bool)
    history_cursor_changed = pyqtSignal(int, int)
    branched_from_history = pyqtSignal(int)
    animation_finished = pyqtSignal(str)
    analyze_game_requested = pyqtSignal(list)

    DRAG_THRESHOLD_PX = 6.0
    ANIM_DURATION_MS = 120

    def __init__(self, flipped=False, size=480, show_end_analyze_button=False):
        super().__init__()
        self.size = size
        self.flipped = flipped
        self.show_end_analyze_button = show_end_analyze_button
        self.margin = size / 24
        self.board_size = size - 2 * self.margin
        self.sq_size = self.board_size / 8
        self.board = chess.Board()
        self.moves: list[chess.Move] = []
        self.view_index = 0
        self.selected = None
        self.arrow_start: chess.Square | None = None
        self._right_click_cancelled_selection = False
        self.arrows: list[tuple[chess.Square, chess.Square]] = []
        self.best_move_arrow: tuple[chess.Square, chess.Square] | None = None
        self.highlighted_squares: set[chess.Square] = set()
        self.move_tags: dict[int, str] = {}
        self.show_move_badges = True
        self.input_locked = False
        self._last_render_key: tuple | None = None
        self.setFixedSize(size, size)

        # Drag-and-drop state
        self._drag_origin_sq: chess.Square | None = None
        self._drag_press_pos: QPointF | None = None
        self._drag_piece: chess.Piece | None = None
        self._dragging = False
        self._drag_overlay = QSvgWidget(self)
        self._drag_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._drag_overlay.hide()

        # Piece slide animation state
        self._anim_piece: chess.Piece | None = None
        self._anim_to_sq: chess.Square | None = None
        self._anim_mover_color: chess.Color | None = None
        self._anim_overlay = QSvgWidget(self)
        self._anim_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._anim_overlay.hide()
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(self.ANIM_DURATION_MS)
        self._anim.valueChanged.connect(self._on_anim_value)
        self._anim.finished.connect(self._on_anim_finished)
        self._anim_start_pos = QPointF()
        self._anim_end_pos = QPointF()

        self.end_overlay = QWidget(self)
        self.end_overlay.setStyleSheet(
            "background: rgba(20, 20, 20, 225);"
            "border-radius: 10px;"
        )
        overlay_layout = QVBoxLayout(self.end_overlay)
        overlay_layout.setContentsMargins(20, 14, 20, 14)
        overlay_layout.setSpacing(10)

        self.banner = QLabel(self.end_overlay)
        self.banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.banner.setStyleSheet(
            "background: transparent;"
            "color: #ffffff;"
            "font-size: 24px;"
            "font-weight: bold;"
        )

        self.analyze_btn = QPushButton("Analyze Game", self.end_overlay)
        self.analyze_btn.setFixedHeight(34)
        self.analyze_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.analyze_btn.setStyleSheet(
            "background: #2f7de1;"
            "color: #ffffff;"
            "font-size: 13px;"
            "font-weight: bold;"
            "padding: 4px 16px;"
            "border: none;"
            "border-radius: 6px;"
        )
        self.analyze_btn.clicked.connect(self._emit_analyze_game)
        self.analyze_btn.setVisible(self.show_end_analyze_button)

        overlay_layout.addWidget(self.banner)
        overlay_layout.addWidget(self.analyze_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.end_overlay.hide()

        self.render()

    def _emit_analyze_game(self):
        if self.moves:
            self.analyze_game_requested.emit(list(self.moves))

    def _board_at_view(self) -> chess.Board:
        b = chess.Board()
        for m in self.moves[: self.view_index]:
            b.push(m)
        return b

    def _square_top_left_px(self, sq: chess.Square) -> QPointF:
        file = chess.square_file(sq)
        rank = chess.square_rank(sq)
        col = (7 - file) if self.flipped else file
        row = rank if self.flipped else (7 - rank)
        return QPointF(self.margin + col * self.sq_size, self.margin + row * self.sq_size)

    def _piece_svg(self, piece: chess.Piece) -> QByteArray:
        px = max(24, int(round(self.sq_size)))
        svg = chess.svg.piece(piece, size=px)
        return QByteArray(svg.encode("utf-8"))

    def is_animating(self) -> bool:
        return self._anim.state() == QVariantAnimation.State.Running

    def _start_slide_animation(
        self,
        piece: chess.Piece,
        from_sq: chess.Square,
        to_sq: chess.Square,
        mover_color: chess.Color | None = None,
    ):
        if from_sq == to_sq:
            self.animation_finished.emit(self._board_at_view().fen())
            return
        self._anim.stop()
        px = max(24, int(round(self.sq_size)))
        self._anim_piece = piece
        self._anim_to_sq = to_sq
        self._anim_mover_color = mover_color if mover_color is not None else piece.color
        self._anim_start_pos = self._square_top_left_px(from_sq)
        self._anim_end_pos = self._square_top_left_px(to_sq)
        self._anim_overlay.setFixedSize(px, px)
        self._anim_overlay.load(self._piece_svg(piece))
        self._anim_overlay.move(int(self._anim_start_pos.x()), int(self._anim_start_pos.y()))
        self._anim_overlay.show()
        self._anim_overlay.raise_()
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.start()
        self.render(record_move=False, emit_analysis=False, force=True)

    def _on_anim_value(self, value: float):
        t = 1.0 - (1.0 - float(value)) ** 3
        x = self._anim_start_pos.x() + (self._anim_end_pos.x() - self._anim_start_pos.x()) * t
        y = self._anim_start_pos.y() + (self._anim_end_pos.y() - self._anim_start_pos.y()) * t
        self._anim_overlay.move(int(round(x)), int(round(y)))

    def _on_anim_finished(self):
        mover = self._anim_mover_color
        self._anim_overlay.hide()
        self._anim_piece = None
        self._anim_to_sq = None
        self._anim_mover_color = None
        self.render(record_move=False, emit_analysis=False, force=True)
        if mover is not None:
            self.animation_finished.emit(self._board_at_view().fen())

    def _cancel_drag(self, render_board: bool = True):
        was_dragging = self._dragging
        self._drag_origin_sq = None
        self._drag_press_pos = None
        self._drag_piece = None
        self._dragging = False
        self._drag_overlay.hide()
        if was_dragging and render_board:
            self.render(record_move=False, emit_analysis=False, force=True)

    def push_programmatic_move(self, move: chess.Move, emit_analysis: bool = True, animate: bool = True):
        active_board = self._board_at_view()
        if active_board.is_game_over(claim_draw=True) or move not in active_board.legal_moves:
            return
        if self.view_index < len(self.moves):
            del self.moves[self.view_index :]
            self.move_tags = {k: v for k, v in self.move_tags.items() if k <= self.view_index}
            self.board = active_board.copy(stack=True)
            self.branched_from_history.emit(self.view_index)

        moved_piece = active_board.piece_at(move.from_square)
        mover = active_board.turn
        move_num = active_board.fullmove_number
        san = active_board.san(move)
        board_before = active_board.copy(stack=False)
        self.board.push(move)
        self.moves.append(move)
        self.view_index = len(self.moves)
        self.selected = None
        self.best_move_arrow = None
        self.render(
            mover_color=mover,
            san=san,
            move_num=move_num,
            board_before=board_before,
            move=move,
            board_after=self.board.copy(stack=False),
            record_move=True,
            emit_analysis=emit_analysis,
        )
        if animate and moved_piece is not None:
            self._start_slide_animation(moved_piece, move.from_square, move.to_square, mover_color=mover)
        else:
            self.animation_finished.emit(self.board.fen())

    def step_back(self):
        if self.view_index > 0:
            self._anim.stop()
            self._anim_overlay.hide()
            self._anim_piece = None
            self._anim_to_sq = None
            self._anim_mover_color = None
            self._cancel_drag(render_board=False)
            self.view_index -= 1
            self.selected = None
            self.arrows.clear()
            self.highlighted_squares.clear()
            self.render(record_move=False)

    def step_forward(self):
        if self.view_index < len(self.moves):
            self._cancel_drag(render_board=False)
            board_before = self._board_at_view()
            move = self.moves[self.view_index]
            moved_piece = board_before.piece_at(move.from_square)
            mover = board_before.turn
            self.view_index += 1
            self.selected = None
            self.arrows.clear()
            self.highlighted_squares.clear()
            self.render(record_move=False)
            if moved_piece is not None:
                self._start_slide_animation(moved_piece, move.from_square, move.to_square, mover_color=mover)

    def set_view_index(self, idx: int, emit_analysis: bool = True):
        self._anim.stop()
        self._anim_overlay.hide()
        self._anim_piece = None
        self._anim_to_sq = None
        self._anim_mover_color = None
        self._cancel_drag(render_board=False)
        idx = max(0, min(len(self.moves), idx))
        self.view_index = idx
        self.selected = None
        self.arrows.clear()
        self.highlighted_squares.clear()
        self.render(record_move=False, emit_analysis=emit_analysis)

    def _toggle_arrow(self, start: chess.Square, end: chess.Square):
        pair = (start, end)
        if pair in self.arrows:
            self.arrows.remove(pair)
        else:
            self.arrows.append(pair)

    def _toggle_highlight(self, sq: chess.Square):
        if sq in self.highlighted_squares:
            self.highlighted_squares.remove(sq)
        else:
            self.highlighted_squares.add(sq)

    def render(
        self,
        mover_color=None,
        san=None,
        move_num=0,
        board_before=None,
        move=None,
        board_after=None,
        record_move=False,
        emit_analysis=True,
        force: bool = False,
    ):
        view_board = self._board_at_view()
        last_move = self.moves[self.view_index - 1] if self.view_index > 0 else None

        draw_board = view_board.copy(stack=False)
        hide_sq: chess.Square | None = None
        if self._dragging and self._drag_origin_sq is not None:
            hide_sq = self._drag_origin_sq
        elif self._anim_piece is not None and self._anim_to_sq is not None:
            hide_sq = self._anim_to_sq
        if hide_sq is not None:
            draw_board.remove_piece_at(hide_sq)

        fill = {}
        for sq in self.highlighted_squares:
            fill[sq] = "#ff6b6b88"

        active_sq = self._drag_origin_sq if self._dragging else self.selected
        if active_sq is not None:
            fill[active_sq] = "#f6f669aa"
            for legal_move in view_board.legal_moves:
                if legal_move.from_square == active_sq:
                    fill[legal_move.to_square] = "#aaa23a88"

        king_sq = view_board.king(view_board.turn) if view_board.is_check() else None
        if king_sq is not None:
            fill[king_sq] = "#ff2a2acc"

        badge = None
        if self.show_move_badges and last_move is not None:
            tag = self.move_tags.get(self.view_index)
            if tag:
                badge = (last_move.to_square, tag)

        combined_arrows = list(self.arrows)
        if self.best_move_arrow is not None and self.best_move_arrow not in combined_arrows:
            combined_arrows.append(self.best_move_arrow)

        render_key = (
            draw_board.fen(),
            self.flipped,
            last_move,
            king_sq,
            tuple(sorted(fill.items())),
            tuple(combined_arrows),
            badge,
            self.size,
        )
        if force or render_key != self._last_render_key:
            self._last_render_key = render_key
            orientation = chess.BLACK if self.flipped else chess.WHITE
            svg = chess.svg.board(
                draw_board,
                orientation=orientation,
                lastmove=last_move,
                check=king_sq,
                fill=fill,
                coordinates=True,
                size=self.size,
            )
            svg = render_svg_with_coords_and_arrows(
                svg,
                combined_arrows,
                flipped=self.flipped,
                badge=badge,
            )
            self.load(QByteArray(svg.encode("utf-8")))

        if self._anim_overlay.isVisible():
            self._anim_overlay.raise_()
        if self._drag_overlay.isVisible():
            self._drag_overlay.raise_()

        if view_board.is_game_over(claim_draw=True):
            self.banner.setText(format_game_over_text(view_board))
            show_analyze = self.show_end_analyze_button and len(self.moves) > 0
            self.analyze_btn.setVisible(show_analyze)
            self.end_overlay.adjustSize()
            self.end_overlay.move(
                (self.width() - self.end_overlay.width()) // 2,
                (self.height() - self.end_overlay.height()) // 2,
            )
            self.end_overlay.show()
            self.end_overlay.raise_()
        else:
            self.end_overlay.hide()

        self.history_cursor_changed.emit(self.view_index, len(self.moves))
        if emit_analysis:
            self.position_changed.emit(
                view_board.fen(),
                mover_color,
                san,
                move_num,
                board_before,
                move,
                board_after,
                record_move,
            )

    def square_from_pos(self, pos):
        x = pos.x() - self.margin
        y = pos.y() - self.margin
        col = int(x // self.sq_size)
        row = int(y // self.sq_size)
        if not (0 <= col <= 7 and 0 <= row <= 7):
            return None

        if self.flipped:
            file = 7 - col
            rank = row
        else:
            file = col
            rank = 7 - row
        return chess.square(file, rank)

    def _try_move(self, active_board: chess.Board, from_sq: chess.Square, to_sq: chess.Square, animate: bool) -> bool:
        move = chess.Move(from_sq, to_sq)
        promo = chess.Move(from_sq, to_sq, promotion=chess.QUEEN)
        if promo in active_board.legal_moves:
            move = promo
        if move in active_board.legal_moves:
            self.push_programmatic_move(move, animate=animate)
            return True
        return False

    def mousePressEvent(self, event):
        if self.parentWidget() is not None:
            self.parentWidget().setFocus()

        if event.button() == Qt.MouseButton.RightButton:
            self._cancel_drag(render_board=False)
            self.arrow_start = None
            if self.selected is not None:
                self.selected = None
                self._right_click_cancelled_selection = True
                self.render(record_move=False, emit_analysis=False)
            else:
                self._right_click_cancelled_selection = False
                self.arrow_start = self.square_from_pos(event.position())
            return

        if event.button() != Qt.MouseButton.LeftButton:
            return

        self._right_click_cancelled_selection = False

        if self.arrows or self.highlighted_squares:
            self.arrows.clear()
            self.highlighted_squares.clear()
            self.render(record_move=False, emit_analysis=False)

        if self.input_locked:
            return

        active_board = self._board_at_view()
        if active_board.is_game_over(claim_draw=True):
            return

        sq = self.square_from_pos(event.position())
        if sq is None:
            return

        piece = active_board.piece_at(sq)

        if self.selected is not None and sq != self.selected:
            if self._try_move(active_board, self.selected, sq, animate=True):
                return

        if piece and piece.color == active_board.turn:
            self._drag_origin_sq = sq
            self._drag_press_pos = event.position()
            self._drag_piece = piece
            self._dragging = False
            self.selected = sq
            self.render(record_move=False, emit_analysis=False)
        else:
            self.selected = None
            self.render(record_move=False, emit_analysis=False)

    def mouseMoveEvent(self, event):
        if self._drag_origin_sq is None or self._drag_piece is None or self._drag_press_pos is None:
            super().mouseMoveEvent(event)
            return

        pos = event.position()
        if not self._dragging:
            if math.hypot(pos.x() - self._drag_press_pos.x(), pos.y() - self._drag_press_pos.y()) < self.DRAG_THRESHOLD_PX:
                return
            self._dragging = True
            px = max(24, int(round(self.sq_size)))
            self._drag_overlay.setFixedSize(px, px)
            self._drag_overlay.load(self._piece_svg(self._drag_piece))
            self._drag_overlay.show()
            self._drag_overlay.raise_()
            self.render(record_move=False, emit_analysis=False, force=True)

        half = self._drag_overlay.width() / 2.0
        self._drag_overlay.move(int(round(pos.x() - half)), int(round(pos.y() - half)))

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            if self._right_click_cancelled_selection:
                self._right_click_cancelled_selection = False
                self.arrow_start = None
                return
            if self.arrow_start is not None:
                end_sq = self.square_from_pos(event.position())
                start_sq = self.arrow_start
                self.arrow_start = None
                if end_sq is not None:
                    if end_sq == start_sq:
                        self._toggle_highlight(start_sq)
                    else:
                        self._toggle_arrow(start_sq, end_sq)
                    self.render(record_move=False, emit_analysis=False)
            return

        if event.button() == Qt.MouseButton.LeftButton and self._drag_origin_sq is not None:
            origin_sq = self._drag_origin_sq
            was_dragging = self._dragging
            self._drag_origin_sq = None
            self._drag_press_pos = None
            self._drag_piece = None
            self._dragging = False
            self._drag_overlay.hide()

            if was_dragging and not self.input_locked:
                active_board = self._board_at_view()
                dest_sq = self.square_from_pos(event.position())
                if dest_sq is not None and dest_sq != origin_sq:
                    if self._try_move(active_board, origin_sq, dest_sq, animate=False):
                        return

            self.render(record_move=False, emit_analysis=False, force=True)
            return

        super().mouseReleaseEvent(event)


class PlayerBar(QWidget):
    def __init__(self, color: chess.Color, name: str, width: int = 480):
        super().__init__()
        self.color = color
        self.name = name
        self.setFixedWidth(width)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(8)

        swatch = QLabel()
        swatch.setFixedSize(12, 12)
        if color == chess.WHITE:
            swatch.setStyleSheet("background: #f3f3f3; border: 1px solid #333333; border-radius: 2px;")
        else:
            swatch.setStyleSheet("background: #222222; border: 1px solid #888888; border-radius: 2px;")

        self.name_label = QLabel(name)
        self.name_label.setStyleSheet("font-size: 13px; font-weight: bold;")

        self.diff_label = QLabel("0")
        self.diff_label.setStyleSheet("font-size: 12px; color: #bbbbbb;")

        layout.addWidget(swatch)
        layout.addWidget(self.name_label)
        layout.addStretch()
        layout.addWidget(self.diff_label)

    def set_player(self, name: str, diff_text: str):
        self.name = name
        self.name_label.setText(name)
        self.diff_label.setText(diff_text)

    def set_diff(self, diff_text: str):
        self.diff_label.setText(diff_text)


class GameView(QWidget):
    back_to_menu_requested = pyqtSignal()
    analyze_game_requested = pyqtSignal(list, str, str)

    def __init__(
        self,
        flipped=False,
        size=480,
        stockfish_path: str | None = None,
        book_path: str | None = None,
        pgn_moves: list[chess.Move] | None = None,
        white_name: str = "White",
        black_name: str = "Black",
        is_live_game: bool = True,
    ):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.is_live_game = is_live_game
        self.white_name = white_name
        self.black_name = black_name
        self.show_move_quality = not is_live_game
        self.player_color = chess.BLACK if flipped else chess.WHITE
        self.opponent_color = chess.WHITE if flipped else chess.BLACK
        self.bot_enabled = False
        self.show_best_move_arrow = False
        self.show_eval_bar = False

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(4)

        board_row = QHBoxLayout()
        board_row.setContentsMargins(0, 0, 0, 0)
        board_row.setSpacing(6)

        left_panel = QVBoxLayout()
        left_panel.setContentsMargins(0, 0, 0, 0)
        left_panel.setSpacing(4)
        log_header = QLabel("Move Quality" if self.show_move_quality else "Moves")
        log_header.setStyleSheet("font-weight: bold; padding: 2px 4px;")
        self.move_log = QListWidget()
        self.move_log.setFixedWidth(185)
        self.move_log.setStyleSheet("font-size: 13px;")
        self.move_log.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.move_log.currentRowChanged.connect(self._on_log_row_changed)
        left_panel.addWidget(log_header)
        left_panel.addWidget(self.move_log)

        self.eval_bar = EvalBar(flipped=flipped, width=42, height=size)
        self.eval_bar.hide()

        board_col = QVBoxLayout()
        board_col.setContentsMargins(0, 0, 0, 0)
        board_col.setSpacing(2)

        top_color = chess.WHITE if flipped else chess.BLACK
        bot_color = chess.BLACK if flipped else chess.WHITE
        top_name = white_name if top_color == chess.WHITE else black_name
        bot_name = black_name if bot_color == chess.BLACK else white_name

        self.top_player_bar = PlayerBar(top_color, top_name, width=size)
        self.board_view = ChessWidget(
            flipped=flipped,
            size=size,
            show_end_analyze_button=self.is_live_game,
        )
        self.board_view.show_move_badges = self.show_move_quality
        self.bottom_player_bar = PlayerBar(bot_color, bot_name, width=size)

        board_col.addWidget(self.top_player_bar)
        board_col.addWidget(self.board_view)
        board_col.addWidget(self.bottom_player_bar)

        board_row.addLayout(left_panel)
        board_row.addWidget(self.eval_bar)
        board_row.addLayout(board_col)

        bottom_bar = QHBoxLayout()
        bottom_bar.setContentsMargins(4, 0, 4, 0)
        bottom_bar.setSpacing(8)

        self.status = QLabel()
        self.status.setStyleSheet("font-size: 12px;")

        self.bot_btn = QPushButton("Bot: OFF")
        self.bot_btn.setCheckable(True)
        self.bot_btn.setChecked(self.bot_enabled)
        self.bot_btn.setFixedHeight(26)
        self.bot_btn.clicked.connect(self._toggle_bot)
        if not self.is_live_game:
            self.bot_btn.hide()

        self.perfect_btn = QPushButton("Play Perfect")
        self.perfect_btn.setFixedHeight(26)
        self.perfect_btn.clicked.connect(self._start_perfect_simulation)
        if self.is_live_game:
            self.perfect_btn.hide()

        self.eval_bar_btn = QPushButton("Eval Bar: OFF")
        self.eval_bar_btn.setCheckable(True)
        self.eval_bar_btn.setChecked(self.show_eval_bar)
        self.eval_bar_btn.setFixedHeight(26)
        self.eval_bar_btn.clicked.connect(self._toggle_eval_bar)

        self.best_arrow_btn = QPushButton("Best Move: OFF")
        self.best_arrow_btn.setCheckable(True)
        self.best_arrow_btn.setChecked(self.show_best_move_arrow)
        self.best_arrow_btn.setFixedHeight(26)
        self.best_arrow_btn.clicked.connect(self._toggle_best_move_arrow)

        self.menu_btn = QPushButton("Main Menu")
        self.menu_btn.setFixedHeight(26)
        self.menu_btn.clicked.connect(self._go_main_menu)

        bottom_bar.addWidget(self.status, 1)
        bottom_bar.addWidget(self.bot_btn)
        bottom_bar.addWidget(self.perfect_btn)
        bottom_bar.addWidget(self.eval_bar_btn)
        bottom_bar.addWidget(self.best_arrow_btn)
        bottom_bar.addWidget(self.menu_btn)

        root_layout.addLayout(board_row)
        root_layout.addLayout(bottom_bar)

        self.pending_moves: dict[
            str,
            list[
                tuple[
                    QListWidgetItem,
                    int,
                    int,
                    chess.Color,
                    str,
                    chess.Board,
                    chess.Move,
                    chess.Board,
                ]
            ],
        ] = {}
        self.fen_evals: dict[str, tuple[float, str, int, str | None]] = {}
        self.mainline_moves: list[chess.Move] = []
        self.mainline_entries: list[tuple[int, int, chess.Color, str, chess.Board, chess.Move, chess.Board, str]] = []
        self.is_branched = False
        self._restoring_mainline = False
        self._syncing_log = False
        self._bot_pending_fen: str | None = None
        self._bot_waiting_anim = False
        self._bot_timer = QTimer(self)
        self._bot_timer.setSingleShot(True)
        self._bot_timer.timeout.connect(self._on_bot_delay_timeout)
        self._sim_active = False
        self._sim_gen = 0
        self._sim_base_fen: str | None = None
        self._sim_outcome_text: str | None = None

        resolved_book = find_book(book_path)
        self.book = None
        if resolved_book:
            try:
                self.book = chess.polyglot.open_reader(resolved_book)
            except Exception as exc:
                print(f"[GameView] Failed to open book {resolved_book}: {exc}")

        resolved_sf = find_stockfish(stockfish_path)
        self.has_engine = resolved_sf is not None
        if not self.has_engine:
            self.perfect_btn.setEnabled(False)
            if self.is_live_game:
                self.bot_enabled = False
                self.bot_btn.setChecked(False)
                self.bot_btn.setText("Bot: OFF")
                self.bot_btn.setEnabled(False)

        book_status = f" | Book: {os.path.basename(resolved_book)}" if self.book else " | Book: none"
        if resolved_sf:
            self.base_status = (
                f"Engine: {os.path.basename(resolved_sf)} "
                f"(T={STOCKFISH_THREADS}, H={STOCKFISH_HASH_MB}MB){book_status}"
            )
        else:
            self.base_status = f"Engine: MISSING (material fallback){book_status}"
        self.status.setText(self.base_status)

        self.worker = EngineWorker(resolved_sf, threads=STOCKFISH_THREADS, hash_mb=STOCKFISH_HASH_MB)
        self.worker.eval_ready.connect(self._on_eval)
        self.worker.sim_step.connect(self._on_sim_step)
        self.worker.sim_finished.connect(self._on_sim_finished)
        self.board_view.position_changed.connect(self._on_position_changed)
        self.board_view.history_cursor_changed.connect(self._on_cursor_changed)
        self.board_view.branched_from_history.connect(self._on_branched_from_history)
        self.board_view.animation_finished.connect(self._on_piece_animation_finished)
        self.board_view.analyze_game_requested.connect(self._on_analyze_game_requested)

        self._update_material_bars()

        if pgn_moves:
            self._load_pgn_moves(pgn_moves)
        else:
            start_fen = self.board_view.board.fen()
            self._maybe_request_bot_move(start_fen)
            self.worker.analyze_fen(start_fen)

    def _on_analyze_game_requested(self, moves: list[chess.Move]):
        if not moves:
            return
        self.analyze_game_requested.emit(moves, self.white_name, self.black_name)

    def _sync_eval_bar(self, fen: str | None = None, blunder_tag: str = ""):
        if not self.show_eval_bar:
            return
        view_fen = fen or self.board_view._board_at_view().fen()
        entry = self.fen_evals.get(view_fen)
        if entry is not None:
            ratio, label, _, _ = entry
            self.eval_bar.set_eval(ratio, label, blunder_tag=blunder_tag)

    def _toggle_eval_bar(self, checked: bool):
        self.show_eval_bar = checked
        self.eval_bar_btn.setText("Eval Bar: ON" if checked else "Eval Bar: OFF")
        self.eval_bar.setVisible(checked)
        if checked:
            view_fen = self.board_view._board_at_view().fen()
            self._sync_eval_bar(view_fen)
            if view_fen not in self.fen_evals:
                self.worker.analyze_fen(view_fen)

    def _start_perfect_simulation(self):
        if self.is_live_game or not self.has_engine or self._sim_active:
            return
        view_board = self.board_view._board_at_view()
        if view_board.is_game_over(claim_draw=True):
            outcome = view_board.outcome(claim_draw=True)
            if outcome and outcome.winner == chess.WHITE:
                self.status.setText("Game already over: White wins")
            elif outcome and outcome.winner == chess.BLACK:
                self.status.setText("Game already over: Black wins")
            else:
                self.status.setText("Game already over: Draw")
            return

        if self.board_view.view_index < len(self.board_view.moves):
            del self.board_view.moves[self.board_view.view_index :]
            self.board_view.move_tags = {
                k: v for k, v in self.board_view.move_tags.items() if k <= self.board_view.view_index
            }
            while self.move_log.count() > self.board_view.view_index:
                self.move_log.takeItem(self.move_log.count() - 1)
            self.board_view.board = view_board.copy(stack=True)
            self.is_branched = True

        base_fen = view_board.fen()
        self._sim_active = True
        self._sim_base_fen = base_fen
        self._sim_outcome_text = None
        self.board_view.input_locked = True
        self.perfect_btn.setEnabled(False)
        self.perfect_btn.setText("Simulating...")
        self.status.setText("Simulating perfect play live...")
        self._sim_gen = self.worker.simulate_perfect(base_fen, max_plies=200, step_delay_ms=45)

    def _on_sim_step(
        self,
        gen: int,
        base_fen: str,
        uci_move: str,
        fen_after: str,
        ratio: float,
        label: str,
        cp: int,
        ply_played: int,
    ):
        if not self._sim_active or gen != self._sim_gen or base_fen != self._sim_base_fen:
            return
        try:
            move = chess.Move.from_uci(uci_move)
        except ValueError:
            return
        if move not in self.board_view.board.legal_moves:
            return

        moved_piece = self.board_view.board.piece_at(move.from_square)
        mover = self.board_view.board.turn
        move_num = self.board_view.board.fullmove_number
        san = self.board_view.board.san(move)
        self.board_view.board.push(move)
        self.board_view.moves.append(move)
        self.board_view.view_index = len(self.board_view.moves)
        self.board_view.best_move_arrow = None

        side_prefix = "W" if mover == chess.WHITE else "B"
        item = QListWidgetItem(f"{move_num}. {side_prefix} {san}  [Sim]")
        item.setForeground(QColor("#4ea8de"))
        self.move_log.addItem(item)
        self._syncing_log = True
        try:
            self.move_log.setCurrentItem(item)
        finally:
            self._syncing_log = False
        self.move_log.scrollToBottom()

        self.fen_evals[fen_after] = (ratio, label, cp, None)
        self.board_view.render(record_move=False, emit_analysis=False)
        if moved_piece is not None:
            self.board_view._start_slide_animation(moved_piece, move.from_square, move.to_square, mover_color=mover)
        self._update_material_bars()
        if self.show_eval_bar:
            self.eval_bar.set_eval(ratio, label)
        self.status.setText(f"Simulating perfect play... ({ply_played} plies: {san})")

    def _on_sim_finished(
        self,
        gen: int,
        base_fen: str,
        outcome_text: str,
        final_fen: str,
        final_ratio: float,
        final_label: str,
        final_cp: int,
    ):
        if gen != self._sim_gen or base_fen != self._sim_base_fen:
            return
        self._sim_active = False
        self._sim_base_fen = None
        self.board_view.input_locked = False
        self.perfect_btn.setEnabled(self.has_engine)
        self.perfect_btn.setText("Play Perfect")

        self.fen_evals[final_fen] = (final_ratio, final_label, final_cp, None)
        self._sim_outcome_text = outcome_text
        if self.show_eval_bar:
            self.eval_bar.set_eval(final_ratio, final_label)
        self.status.setText(outcome_text)

    def _is_bot_turn(self, board: chess.Board) -> bool:
        return (
            self.is_live_game
            and self.bot_enabled
            and self.has_engine
            and self.board_view.view_index == len(self.board_view.moves)
            and not board.is_game_over(claim_draw=True)
            and board.turn == self.opponent_color
        )

    def _on_piece_animation_finished(self, fen: str):
        if not self._bot_waiting_anim:
            return
        self._bot_waiting_anim = False
        board = self.board_view._board_at_view()
        if board.fen() == fen and self._is_bot_turn(board):
            self._bot_timer.start(BOT_MOVE_DELAY_MS)

    def _on_bot_delay_timeout(self):
        board = self.board_view._board_at_view()
        if self._is_bot_turn(board):
            self._maybe_request_bot_move(board.fen())

    def _maybe_request_bot_move(self, fen: str):
        board = self.board_view._board_at_view()
        if board.fen() != fen or not self._is_bot_turn(board):
            self._bot_pending_fen = None
            self._bot_waiting_anim = False
            self._bot_timer.stop()
            self.board_view.input_locked = False
            return

        if self.board_view.is_animating():
            self._bot_waiting_anim = True
            self.board_view.input_locked = True
            return

        cached = self.fen_evals.get(fen)
        if cached and cached[3]:
            self._play_bot_uci(board, cached[3])
            return

        self._bot_pending_fen = fen
        self.board_view.input_locked = True
        self.status.setText("Stockfish is thinking...")

    def _play_bot_uci(self, board: chess.Board, best_uci: str):
        try:
            move = chess.Move.from_uci(best_uci)
        except ValueError:
            self._bot_pending_fen = None
            self.board_view.input_locked = False
            return
        if move not in board.legal_moves:
            self._bot_pending_fen = None
            self.board_view.input_locked = False
            return
        self._bot_pending_fen = None
        self.board_view.input_locked = False
        self.board_view.push_programmatic_move(move, animate=True)

    def _toggle_bot(self, checked: bool):
        self.bot_enabled = checked and self.has_engine
        self.bot_btn.setText("Bot: ON" if self.bot_enabled else "Bot: OFF")
        view_board = self.board_view._board_at_view()
        if self.bot_enabled:
            self._maybe_request_bot_move(view_board.fen())
        else:
            self._bot_timer.stop()
            self._bot_waiting_anim = False
            self._bot_pending_fen = None
            self.board_view.input_locked = False
            self.status.setText(self.base_status)

    def _sync_best_move_arrow(self, fen: str | None = None):
        if not self.show_best_move_arrow:
            if self.board_view.best_move_arrow is not None:
                self.board_view.best_move_arrow = None
                self.board_view.render(record_move=False, emit_analysis=False)
            return

        view_board = self.board_view._board_at_view()
        if view_board.is_game_over(claim_draw=True):
            arrow = None
        else:
            target_fen = fen or view_board.fen()
            entry = self.fen_evals.get(target_fen)
            best_uci = entry[3] if entry is not None else None
            arrow = None
            if best_uci:
                try:
                    mv = chess.Move.from_uci(best_uci)
                    if mv in view_board.legal_moves:
                        arrow = (mv.from_square, mv.to_square)
                except ValueError:
                    arrow = None

        if arrow != self.board_view.best_move_arrow:
            self.board_view.best_move_arrow = arrow
            self.board_view.render(record_move=False, emit_analysis=False)

    def _toggle_best_move_arrow(self, checked: bool):
        self.show_best_move_arrow = checked
        self.best_arrow_btn.setText("Best Move: ON" if checked else "Best Move: OFF")
        self._sync_best_move_arrow()

    def _go_main_menu(self):
        self._cleanup()
        self.back_to_menu_requested.emit()

    def _update_material_bars(self):
        view_board = self.board_view._board_at_view()
        self.top_player_bar.set_diff(format_material_advantage(view_board, self.top_player_bar.color))
        self.bottom_player_bar.set_diff(format_material_advantage(view_board, self.bottom_player_bar.color))

    def _on_branched_from_history(self, keep_ply: int):
        while self.move_log.count() > keep_ply:
            self.move_log.takeItem(self.move_log.count() - 1)
        self.board_view.show_move_badges = self.show_move_quality
        self.pending_moves.clear()
        self._sim_outcome_text = None
        if self.mainline_moves:
            self.is_branched = True

    def _restore_mainline(self, target_view_index: int):
        if not self.mainline_moves:
            return
        self._sim_gen = self.worker.cancel_simulation()
        self._sim_active = False
        self._sim_base_fen = None
        self.board_view.input_locked = False
        self.perfect_btn.setEnabled(self.has_engine)
        self.perfect_btn.setText("Play Perfect")
        self._sim_outcome_text = None
        self._restoring_mainline = True
        try:
            self.is_branched = False
            self.pending_moves.clear()
            self.board_view.show_move_badges = self.show_move_quality
            self.board_view.moves = list(self.mainline_moves)
            self.board_view.board = chess.Board()
            for m in self.mainline_moves:
                self.board_view.board.push(m)

            self._syncing_log = True
            try:
                self.move_log.clear()
                self.board_view.move_tags.clear()
                fens_to_analyze: list[str] = []

                for ply, move_num, mover, san, board_before, move, board_after, fen_after in self.mainline_entries:
                    cached = self.fen_evals.get(fen_after)
                    side_prefix = "W" if mover == chess.WHITE else "B"
                    if not self.show_move_quality:
                        item = QListWidgetItem(f"{move_num}. {side_prefix} {san}")
                    elif cached is not None:
                        before_entry = self.fen_evals.get(board_before.fen())
                        prev_cp = before_entry[2] if before_entry is not None else None
                        before_best_uci = before_entry[3] if before_entry is not None else None
                        tag, _ = self._classify_move(
                            mover, prev_cp, cached[2], before_best_uci, board_before, move, True
                        )
                        self.board_view.move_tags[ply] = tag
                        item = QListWidgetItem(f"{move_num}. {side_prefix} {san}  [{tag}]")
                        item.setForeground(QColor(TAG_COLORS.get(tag, "#9aa0a6")))
                    else:
                        item = QListWidgetItem(f"{move_num}. {side_prefix} {san}  …")
                        self.pending_moves.setdefault(fen_after, []).append(
                            (item, ply, move_num, mover, san, board_before, move, board_after)
                        )
                        fens_to_analyze.append(fen_after)
                    self.move_log.addItem(item)
            finally:
                self._syncing_log = False

            if fens_to_analyze:
                self.worker.analyze_queue(fens_to_analyze)
            self.board_view.set_view_index(target_view_index, emit_analysis=False)
            self._update_material_bars()
            self._sync_best_move_arrow()
            view_fen = self.board_view._board_at_view().fen()
            self._sync_eval_bar(view_fen)
            if view_fen not in self.fen_evals:
                self.worker.analyze_fen(view_fen)
        finally:
            self._restoring_mainline = False

    def _load_pgn_moves(self, moves: list[chess.Move]):
        board = chess.Board()
        fens_to_analyze: list[str] = [board.fen()]
        entries = []
        mainline_moves: list[chess.Move] = []
        mainline_entries: list[tuple[int, int, chess.Color, str, chess.Board, chess.Move, chess.Board, str]] = []

        for ply, move in enumerate(moves, start=1):
            if move not in board.legal_moves:
                break
            mover = board.turn
            move_num = board.fullmove_number
            san = board.san(move)
            board_before = board.copy(stack=False)
            board.push(move)
            board_after = board.copy(stack=False)
            fen_after = board_after.fen()

            side_prefix = "W" if mover == chess.WHITE else "B"
            label_text = f"{move_num}. {side_prefix} {san}  …" if self.show_move_quality else f"{move_num}. {side_prefix} {san}"
            item = QListWidgetItem(label_text)
            self.move_log.addItem(item)

            self.board_view.moves.append(move)
            self.board_view.board.push(move)
            mainline_moves.append(move)
            mainline_entries.append((ply, move_num, mover, san, board_before, move, board_after, fen_after))
            entries.append((item, ply, move_num, mover, san, board_before, move, board_after, fen_after))
            fens_to_analyze.append(fen_after)

        self.mainline_moves = mainline_moves
        self.mainline_entries = mainline_entries
        self.is_branched = False

        for item, ply, move_num, mover, san, board_before, move, board_after, fen_after in entries:
            self.pending_moves.setdefault(fen_after, []).append(
                (item, ply, move_num, mover, san, board_before, move, board_after)
            )

        self.board_view.set_view_index(0, emit_analysis=False)
        self._update_material_bars()
        seen: set[str] = set()
        deduped_fens = [
            f for f in fens_to_analyze if not (f in seen or seen.add(f) or f in self.fen_evals)
        ]
        self.status.setText(f"Analyzing PGN ({len(entries)} moves)...")
        if deduped_fens:
            self.worker.analyze_queue(deduped_fens)

    def _on_log_row_changed(self, row: int):
        if self._syncing_log or row < 0:
            return
        self.board_view.set_view_index(row + 1)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Left:
            self.board_view.step_back()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Right:
            self.board_view.step_forward()
            event.accept()
            return
        super().keyPressEvent(event)

    def _on_cursor_changed(self, view_index: int, total_moves: int):
        if (
            not self._restoring_mainline
            and self.is_branched
            and view_index <= len(self.mainline_moves)
            and self.board_view.moves[:view_index] == self.mainline_moves[:view_index]
        ):
            self._restore_mainline(view_index)
            return

        self._update_material_bars()

        self._syncing_log = True
        try:
            if view_index == 0:
                self.move_log.clearSelection()
                self.move_log.setCurrentRow(-1)
            else:
                row = view_index - 1
                if 0 <= row < self.move_log.count():
                    self.move_log.setCurrentRow(row)
                    self.move_log.scrollToItem(self.move_log.item(row))
        finally:
            self._syncing_log = False

        view_board = self.board_view._board_at_view()
        view_fen = view_board.fen()
        self._sync_eval_bar(view_fen)
        self._sync_best_move_arrow(view_fen)
        self._maybe_request_bot_move(view_fen)

        if self._sim_active:
            self.status.setText("Simulating perfect play live...")
        elif self._bot_pending_fen == view_fen:
            self.status.setText("Stockfish is thinking...")
        elif self._sim_outcome_text and view_index == total_moves:
            self.status.setText(self._sim_outcome_text)
        elif view_board.is_game_over(claim_draw=True) and view_index == total_moves:
            self.status.setText(format_game_over_text(view_board))
        elif view_index < total_moves:
            self.status.setText(f"Reviewing move {view_index}/{total_moves} (play to branch, Right for live)")
        else:
            self.status.setText(self.base_status)

    def _on_position_changed(
        self,
        fen: str,
        mover_color,
        san,
        move_num: int,
        board_before,
        move,
        board_after,
        record_move: bool,
    ):
        self._update_material_bars()
        if record_move and mover_color is not None and san is not None:
            ply = len(self.board_view.moves)
            side_prefix = "W" if mover_color == chess.WHITE else "B"
            label_text = f"{move_num}. {side_prefix} {san}  …" if self.show_move_quality else f"{move_num}. {side_prefix} {san}"
            item = QListWidgetItem(label_text)
            self.move_log.addItem(item)
            self._syncing_log = True
            try:
                self.move_log.setCurrentItem(item)
            finally:
                self._syncing_log = False
            self.move_log.scrollToBottom()
            self.pending_moves.setdefault(fen, []).append(
                (item, ply, move_num, mover_color, san, board_before, move, board_after)
            )
        self._sync_best_move_arrow(fen)
        if mover_color == self.player_color and self.bot_enabled:
            self._bot_waiting_anim = True
            self._bot_timer.stop()
        else:
            self._maybe_request_bot_move(fen)
        if fen not in self.fen_evals:
            self.worker.analyze_fen(fen)

    def _is_book_move(self, board_before: chess.Board, move: chess.Move) -> bool:
        if self.book is None:
            return False
        try:
            return any(entry.move == move for entry in self.book.find_all(board_before))
        except Exception:
            return False

    def _classify_move(
        self,
        mover: chess.Color,
        prev_cp: int | None,
        after_cp: int,
        before_best_uci: str | None,
        board_before: chess.Board,
        move: chess.Move,
        is_engine: bool,
    ) -> tuple[str, str]:
        if self._is_book_move(board_before, move):
            return "Book", ""
        if not is_engine or prev_cp is None:
            return "Good", ""

        p_before = cp_to_win_prob(prev_cp if mover == chess.WHITE else -prev_cp)
        p_after = cp_to_win_prob(after_cp if mover == chess.WHITE else -after_cp)
        ep_loss = p_before - p_after

        is_best = before_best_uci is not None and move.uci() == before_best_uci

        if ep_loss >= 0.20:
            return "??", "BLUNDER"
        if ep_loss >= 0.10:
            if p_before < 0.70 and ep_loss >= 0.15:
                return "Miss", ""
            return "?", ""
        if ep_loss >= 0.05:
            return "?!", ""
        if is_best and (
            (p_before < 0.35 and p_after >= 0.50)
            or (p_before <= 0.60 and p_after >= 0.80)
        ):
            return "Great", ""
        if is_best and ep_loss <= 0.02:
            return "Best", ""
        return "Good", ""

    def _on_eval(
        self,
        fen: str,
        ratio: float,
        label: str,
        white_cp: int,
        best_uci: str | None,
        best_white_cp: int,
        is_engine: bool,
    ):
        self.fen_evals[fen] = (ratio, label, white_cp, best_uci)
        blunder_tag = ""
        updated_badge = False

        bucket = self.pending_moves.get(fen)
        if bucket:
            item, ply, move_num, mover, san, board_before, move, _ = bucket.pop(0)
            if not bucket:
                self.pending_moves.pop(fen, None)

            before_entry = self.fen_evals.get(board_before.fen())
            prev_cp = before_entry[2] if before_entry is not None else None
            before_best_uci = before_entry[3] if before_entry is not None else None
            tag, blunder_tag = self._classify_move(
                mover, prev_cp, white_cp, before_best_uci, board_before, move, is_engine
            )
            if self.show_move_quality:
                self.board_view.move_tags[ply] = tag
                updated_badge = self.board_view.show_move_badges and self.board_view.view_index == ply
                side_prefix = "W" if mover == chess.WHITE else "B"
                item.setText(f"{move_num}. {side_prefix} {san}  [{tag}]")
                item.setForeground(QColor(TAG_COLORS.get(tag, "#9aa0a6")))
            if blunder_tag and self.show_move_quality:
                side = "White" if mover == chess.WHITE else "Black"
                self.base_status = f"Blunder by {side} on {san}"
            elif is_engine:
                self.base_status = "Stockfish active"

        view_board = self.board_view._board_at_view()
        view_fen = view_board.fen()

        if self._bot_pending_fen == fen and fen == view_fen and best_uci and not self._bot_waiting_anim and not self._bot_timer.isActive():
            self._play_bot_uci(view_board, best_uci)
            return

        if fen == view_fen:
            self._sync_best_move_arrow(fen)
        if updated_badge:
            self.board_view.render(record_move=False, emit_analysis=False, force=True)
        elif fen == view_fen:
            if self._sim_outcome_text and self.board_view.view_index == len(self.board_view.moves):
                self.status.setText(self._sim_outcome_text)
            elif view_board.is_game_over(claim_draw=True) and self.board_view.view_index == len(self.board_view.moves):
                self.status.setText(format_game_over_text(view_board))
            elif self.board_view.view_index == len(self.board_view.moves):
                self.status.setText(self.base_status)
            if self.show_eval_bar:
                self.eval_bar.set_eval(ratio, label, blunder_tag=blunder_tag if self.show_move_quality else "")
            if self.board_view.show_move_badges and self.board_view.view_index in self.board_view.move_tags:
                self.board_view.render(record_move=False, emit_analysis=False)

    def _cleanup(self):
        self._bot_timer.stop()
        self._bot_waiting_anim = False
        self._sim_active = False
        self._sim_base_fen = None
        self._bot_pending_fen = None
        self.board_view.input_locked = False
        self.worker.stop()
        if self.book is not None:
            try:
                self.book.close()
            except Exception:
                pass
            self.book = None

    def closeEvent(self, event):
        self._cleanup()
        super().closeEvent(event)


class SidePicker(QWidget):
    def __init__(self, on_choose, on_analyze_pgn):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(12)

        title = QLabel("Choose your side")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 26px; font-weight: bold;")

        buttons = QHBoxLayout()
        white_btn = QPushButton("White")
        black_btn = QPushButton("Black")
        analyze_btn = QPushButton("Analyze")
        for btn in (white_btn, black_btn, analyze_btn):
            btn.setFixedSize(130, 48)

        white_btn.clicked.connect(lambda: on_choose(False))
        black_btn.clicked.connect(lambda: on_choose(True))
        analyze_btn.clicked.connect(self._toggle_pgn)

        buttons.addWidget(white_btn)
        buttons.addWidget(black_btn)
        buttons.addWidget(analyze_btn)

        self.pgn_box = QPlainTextEdit()
        self.pgn_box.setPlaceholderText("Paste PGN here (e.g. 1. e4 e5 2. Nf3 Nc6 ...)")
        self.pgn_box.setFixedHeight(140)
        self.pgn_box.hide()

        self.submit_pgn_btn = QPushButton("Run Analysis")
        self.submit_pgn_btn.setFixedHeight(38)
        self.submit_pgn_btn.clicked.connect(self._emit_pgn)
        self.submit_pgn_btn.hide()

        self.pgn_error = QLabel("")
        self.pgn_error.setStyleSheet("color: #d92626; font-size: 12px;")
        self.pgn_error.hide()

        self._on_analyze_pgn = on_analyze_pgn

        layout.addWidget(title)
        layout.addLayout(buttons)
        layout.addWidget(self.pgn_box)
        layout.addWidget(self.submit_pgn_btn)
        layout.addWidget(self.pgn_error)

    def _toggle_pgn(self):
        show = not self.pgn_box.isVisible()
        self.pgn_box.setVisible(show)
        self.submit_pgn_btn.setVisible(show)
        self.pgn_error.hide()
        if show:
            self.pgn_box.setFocus()

    def _emit_pgn(self):
        raw = self.pgn_box.toPlainText().strip()
        if not raw:
            self.pgn_error.setText("Paste a PGN first.")
            self.pgn_error.show()
            return
        game = chess.pgn.read_game(io.StringIO(raw))
        moves = list(game.mainline_moves()) if game is not None else []
        if not moves:
            self.pgn_error.setText("Could not parse any legal moves from that PGN.")
            self.pgn_error.show()
            return
        white_name = game.headers.get("White", "White").strip() or "White" if game is not None else "White"
        black_name = game.headers.get("Black", "Black").strip() or "Black" if game is not None else "Black"
        self.pgn_error.hide()
        self._on_analyze_pgn(moves, white_name, black_name)


class MainWindow(QStackedWidget):
    def __init__(
        self,
        size=480,
        stockfish_path: str | None = STOCKFISH_PATH,
        book_path: str | None = None,
    ):
        super().__init__()
        self.size = size
        self.stockfish_path = stockfish_path
        self.book_path = book_path
        self.setMinimumSize(size + 290, size + 90)
        self.resize(size + 360, size + 100)
        self.setWindowTitle("Live Chess")

        self.picker = SidePicker(self.start_game, self.analyze_pgn)
        self.addWidget(self.picker)

    def _open_game_view(self, game_view: GameView):
        game_view.back_to_menu_requested.connect(self.return_to_menu)
        game_view.analyze_game_requested.connect(self.analyze_pgn)
        self.addWidget(game_view)
        self.setCurrentWidget(game_view)
        game_view.setFocus()

    def return_to_menu(self):
        current = self.currentWidget()
        self.setCurrentWidget(self.picker)
        if isinstance(current, GameView):
            current._cleanup()
            self.removeWidget(current)
            current.deleteLater()
        self.picker.setFocus()

    def start_game(self, flipped: bool):
        game_view = GameView(
            flipped=flipped,
            size=self.size,
            stockfish_path=self.stockfish_path,
            book_path=self.book_path,
            white_name="White",
            black_name="Black",
            is_live_game=True,
        )
        self._open_game_view(game_view)

    def analyze_pgn(self, moves: list[chess.Move], white_name: str = "White", black_name: str = "Black"):
        current = self.currentWidget()
        game_view = GameView(
            flipped=False,
            size=self.size,
            stockfish_path=self.stockfish_path,
            book_path=self.book_path,
            pgn_moves=moves,
            white_name=white_name,
            black_name=black_name,
            is_live_game=False,
        )
        self._open_game_view(game_view)
        if isinstance(current, GameView):
            current._cleanup()
            self.removeWidget(current)
            current.deleteLater()

    def closeEvent(self, event):
        current = self.currentWidget()
        if isinstance(current, GameView):
            current._cleanup()
        super().closeEvent(event)


app = QApplication(sys.argv)
win = MainWindow(480, stockfish_path=STOCKFISH_PATH)
win.show()
sys.exit(app.exec())