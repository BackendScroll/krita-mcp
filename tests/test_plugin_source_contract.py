"""Static acceptance checks for Krita-only code that cannot import headlessly."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest


SOURCE_PATH = Path(__file__).parents[1] / "krita-plugin" / "kritamcp" / "__init__.py"


class PluginSourceContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_only_v5_http_surface_is_registered(self):
        self.assertIn('"/v5/capabilities"', self.source)
        self.assertIn('"/v5/command"', self.source)
        # v5 is a clean cutover, not a dual-version bridge: the old v4 paths
        # must not still be accepted anywhere in the routing.
        self.assertNotIn('"/v4/capabilities"', self.source)
        self.assertNotIn('"/v4/command"', self.source)
        self.assertNotIn('"native_paint_path"', self.source)
        self.assertNotIn('"batch_actions"', self.source)
        self.assertNotIn('"new_canvas"', self.source)

    def _function(self, name):
        return next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, ast.FunctionDef) and node.name == name
        )

    @staticmethod
    def _called_attributes(node):
        return [
            child.func.attr
            for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
        ]

    def test_logical_stroke_uses_one_native_primitive(self):
        # A stroke must reach Krita as a single native primitive: one delegated
        # line call, or one paintPath — never decomposed into many segments.
        attributes = self._called_attributes(self._function("_paint_one"))
        self.assertEqual(attributes.count("_paint_line"), 1)
        self.assertEqual(attributes.count("paintPath"), 1)
        self.assertEqual(attributes.count("paintLine"), 0)

    def test_paint_line_probes_both_endpoint_signatures(self):
        # paintLine's endpoint type differs between Krita builds, so the helper
        # probes QPointF then falls back to QPoint. The three occurrences are
        # mutually exclusive branches; exactly one runs per stroke.
        paint_line = self._function("_paint_line")
        self.assertEqual(self._called_attributes(paint_line).count("paintLine"), 3)
        self.assertEqual(self._called_attributes(paint_line).count("toPoint"), 2)
        handlers = [n for n in ast.walk(paint_line) if isinstance(n, ast.ExceptHandler)]
        self.assertTrue(
            any(getattr(h.type, "id", None) == "TypeError" for h in handlers),
            "the probe must fall back on TypeError",
        )

    def test_capture_has_an_explicit_pixel_guard(self):
        self.assertIn("MAX_CAPTURE_PIXELS", self.source)
        self.assertIn("capture_too_large", self.source)

    def _first_call_line(self, node, attribute):
        lines = [
            child.lineno
            for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == attribute
        ]
        return min(lines) if lines else None

    def test_view_bound_commands_activate_their_own_document_first(self):
        # Krita's actions, Document.setActiveNode() and the view's brush
        # settings act on the active view. A commit with another tab active
        # merged nothing in the run's document (run 20261013T155006Z).
        for name, acts_through in (
            ("_commit_transaction", "trigger"),
            ("_flatten_layer", "trigger"),
            ("_paint_strokes", "currentBrushPreset"),
            ("_render_brush_probe", "currentBrushPreset"),
        ):
            with self.subTest(name):
                function = self._function(name)
                activated = self._first_call_line(function, "_view_for")
                self.assertIsNotNone(activated, f"{name} must call _view_for")
                for later in (acts_through, "setActiveNode", "createNode"):
                    line = self._first_call_line(function, later)
                    if line is not None:
                        self.assertLess(activated, line, f"{name}: _view_for before {later}")
        for name in ("_commit_transaction", "_flatten_layer"):
            with self.subTest(name):
                function = self._function(name)
                self.assertLess(
                    self._first_call_line(function, "_require_active_node"),
                    self._first_call_line(function, "trigger"),
                    f"{name} must verify the active layer right before the action",
                )
        self.assertNotIn("self._active_view(", self.source)

    def test_transactions_do_not_snapshot_pixels(self):
        self.assertNotIn("snapshot_paint", self.source)
        self.assertIn("TRANSACTION_PREFIX", self.source)
        self.assertIn("mergeDown", self.source)

    def test_orphan_cleanup_is_explicit_and_refuses_live_transactions(self):
        self.assertIn('params.get("orphan_cleanup") is True', self.source)
        self.assertIn('transaction.get("layer_id") == node_id', self.source)
        self.assertIn('"transaction_active"', self.source)

    def test_trace_bounds_allow_for_textured_scattered_brush_dabs(self):
        self.assertIn("float(size) * 2.0 + 3.0", self.source)

    def test_accept_loop_survives_a_failure_inside_serve_forever(self):
        # An exception escaping serve_forever() ends the accept thread while
        # the listening socket stays bound: the process looks alive and the
        # socket stays in LISTEN, but connections pile up unanswered in the
        # accept queue forever. serve_forever() calls service_actions() and
        # selector.select() outside any try/except, so that escape is real.
        # run() must therefore supervise the loop rather than let it exit.
        run = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, ast.FunctionDef)
            and node.name == "run"
            and any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "serve_forever"
                for call in ast.walk(node)
            )
        )
        self.assertTrue(
            any(isinstance(node, ast.Try) for node in ast.walk(run)),
            "serve_forever must run inside a try block",
        )
        self.assertTrue(
            any(isinstance(node, (ast.While, ast.For)) for node in ast.walk(run)),
            "a dead accept loop must be rebuilt, not left dead",
        )

    def test_serve_loop_failures_are_not_silent(self):
        # The action-level error log only covers command dispatch. Serve-loop
        # and per-connection failures previously went to stderr, which is
        # invisible inside a running Krita -- that is why the recorded stall
        # left an empty error log.
        self.assertIn('log_unhandled_error(None, "serve_forever")', self.source)
        self.assertIn("def handle_error", self.source)
        self.assertIn("def log_event", self.source)

    def test_every_close_clears_the_dirty_flag_first(self):
        # Document.close() blocks forever on Krita's native "save changes?"
        # dialog for a modified document, and batch mode does not suppress it,
        # so a bare close() on a dirtied document hangs the main thread.
        closes = [
            node
            for node in ast.walk(self.tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "close"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "document"
        ]
        self.assertTrue(closes, "expected at least one document.close() call")
        self.assertEqual(
            self.source.count("document.setModified(False)"),
            len(closes),
            "every document.close() must be preceded by setModified(False)",
        )

    def test_main_thread_drain_is_not_reentrant(self):
        # Krita's main-thread operations pump the Qt event loop, which re-enters
        # the drain timer while a command is still mid-flight. Running a second
        # command from inside the first would interleave two brush operations
        # on one document.
        drain = self._function("process_commands")
        self.assertTrue(
            any(isinstance(node, ast.Try) for node in ast.walk(drain)),
            "the drain must reset its guard in a finally block",
        )
        self.assertIn("_draining", self.source)

    def test_content_neutral_operations_restore_the_dirty_flag(self):
        # A probe adds a layer, paints, captures and removes it; a rollback
        # discards its candidate. Both leave the document content-identical,
        # but Krita still marks it dirty, so a canvas nobody edited prompts
        # "save changes?" on close -- and calibration runs ~144 probes against
        # whatever document is active.
        probe = self._function("_render_brush_probe")
        self.assertIn(
            "modified",
            self._called_attributes(probe),
            "the probe must read the dirty flag before touching the document",
        )
        self.assertIn(
            "setModified",
            self._called_attributes(probe),
            "the probe must restore the dirty flag it found",
        )
        rollback = self._function("_rollback_internal")
        self.assertNotIn(
            "setModified",
            self._called_attributes(rollback),
            "a rollback must NOT restore the dirty flag: the restore shipped"
            " twice and failed live both times (runbook OPEN item), and the"
            " flush+restore dance is where the bridge wedges (see"
            " test_rollback_must_not_block). A rollback is an abort path on a"
            " document that is genuinely dirty afterwards.",
        )
        # The probe keeps its capture-and-restore: it must leave a canvas"
        # nobody edited unmodified.
        self.assertIn(
            "modified",
            self._called_attributes(self._function("_begin_transaction")),
        )
        self.assertIn('transaction["was_modified"] = was_modified', self.source)

    def test_dirty_flag_is_restored_after_the_async_work_is_flushed(self):
        # remove()/refreshProjection() are asynchronous: the scheduler
        # re-marks the document dirty after the call returns, so a
        # setModified() that is not preceded by waitForDone() lands too early
        # and is silently undone. Measured: without the flush the document
        # still read modified=True on the very next command.
        #
        # ROLLBACK IS THE EXCEPTION: it must not block at all -- see
        # test_rollback_must_not_block. The probe keeps the flush+restore.
        calls = self._called_attributes(self._function("_render_brush_probe"))
        self.assertIn("_settle", calls, "the probe must flush async work")
        self.assertLess(
            calls.index("_settle"),
            calls.index("setModified"),
            "the probe must flush before restoring the dirty flag",
        )

    def test_commit_does_not_clear_the_dirty_flag(self):
        # Committing a transaction is a real edit and must leave the document
        # dirty; only the content-neutral paths restore the flag.
        self.assertNotIn(
            "setModified",
            self._called_attributes(self._function("_commit_transaction")),
        )

    def test_rollback_must_not_block(self):
        # 2026-09-16, proven with py-spy --native and a full eu-stack dump:
        # rollback's refreshProjection() + waitForDone() sat on the Krita main
        # thread inside KisImage::waitForDone while every projection-update
        # worker blocked in QReadWriteLock::lockForRead with no writer -- the
        # modal busy-wait dialog starved the bridge accept loop and the run
        # wedged three times in a row, always at rollback. A rollback is an
        # abort path: it may remove the candidate and return, nothing more.
        rollback = self._function("_rollback_internal")
        self.assertNotIn("refreshProjection", self._called_attributes(rollback))
        self.assertNotIn("waitForDone", self._called_attributes(rollback))

    def test_save_export_and_projection_are_distinct(self):
        self.assertIn("document.saveAs", self.source)
        self.assertIn("document.save()", self.source)
        self.assertIn("document.exportImage", self.source)
        self.assertIn("document.projection", self.source)
        self.assertIn("Format_RGBA8888", self.source)

    def test_read_pixels_settles_reads_the_projection_and_writes_no_file(self):
        handler = self._function("_read_pixels")
        calls = self._called_attributes(handler)
        self.assertIn("_settle", calls)
        self.assertIn("_srgb8_projection", calls)
        self.assertIn("_scaled", calls)
        self.assertNotIn("save", calls)
        self.assertNotIn("resolve_write", calls)
        self.assertIn('"read_pixels": self._read_pixels', self.source)

    def test_read_pixels_converts_to_rgba8888_after_scaling(self):
        # The bytes go out labelled "rgba8"; QImage.scaled may change the
        # format on another Qt build, so the handler converts after scaling.
        self.assertIn("convertToFormat", self._called_attributes(self._function("_read_pixels")))

    def test_capture_and_read_pixels_share_one_scaler(self):
        self.assertIn("_scaled", self._called_attributes(self._function("_save_projection")))


if __name__ == "__main__":
    unittest.main()


class RefreshProjectionContractTests(unittest.TestCase):
    """refreshProjection blocks in KisImage::waitForDone, which pops a modal
    busy-wait dialog whose nested event loop starves accept().

    Revised 2026-09-16 (night) after a live reproduction: Recv-Q climbed on
    :5678 while Krita's main thread sat idle in do_sys_poll at 0.0% CPU, so
    per-stroke refreshes were removed from the stroke loop entirely. The
    refresh now happens ONCE per capture_region -- roughly 1/42 of the old
    exposure -- which is also the only place correctness demands it, since a
    stale projection makes the critic compare two identical images."""

    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def _function(self, name):
        return next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, ast.FunctionDef) and node.name == name
        )

    @staticmethod
    def _called_attributes(node):
        return [
            child.func.attr
            for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
        ]

    def test_paint_one_does_not_refresh_the_projection(self):
        self.assertNotIn(
            "refreshProjection",
            self._called_attributes(self._function("_paint_one")),
            "_paint_one sits in the stroke hot loop; a per-stroke "
            "refreshProjection multiplies the modal-wait deadlock exposure "
            "thousands-fold",
        )

    def test_traced_strokes_capture_without_refreshing_the_projection(self):
        """Re-inverted 2026-09-18: the per-stroke trace is now the byte diff
        of the candidate layer's pixelData bbox (trace_diff_rgba), which
        never touches the projection -- so refreshProjection() is gone from
        the traced-stroke path entirely.

        History: the refresh was restored 2026-09-17 because without it a
        meaningful fraction of projection trace crops came back showing no
        stroke mark (std=0.00, run 20260916T220226Z) and the composite
        failed build_stroke_gif's SSIM >= 0.98 gate. The 2026-09-17 gdb
        backtrace then proved refreshProjection itself blocks in
        KisImage::waitForDone behind a MODAL busy-wait dialog holding the
        GIL -- it killed run 20260917T072117Z with 4 bridge_stalls. The
        pixelData diff answers the same staleness problem with no projection
        read at all. refreshProjection may only appear in _paint_strokes'
        FALLBACK branch (eraser strokes and diff failures), which cannot be
        the default path.
        """
        func = self._function("_paint_strokes")
        trace_branches = [
            node
            for node in ast.walk(func)
            if isinstance(node, ast.If)
            and "trace_directory" in ast.dump(node.test)
            and "None" in ast.dump(node.test)
        ]
        self.assertTrue(trace_branches, "the trace branch must exist")
        # Every trace-branch If whose TEST does not name the fallback (i.e.
        # the fast, default path) must be projection-free.
        for branch in trace_branches:
            if "trace_path" in ast.dump(branch.test):
                continue  # the fallback branch: erase strokes / failed diffs
            for node in ast.walk(branch):
                self.assertNotIn(
                    "refreshProjection",
                    self._called_attributes(node) if isinstance(node, ast.Call) else [],
                    "the default traced path must not refresh the projection",
                )
        # And the diff function must actually be in play (bare-name import,
        # so match Name calls, not attribute calls).
        name_calls = [
            child.func.id
            for child in ast.walk(self._function("_paint_one"))
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        ]
        self.assertIn(
            "trace_diff_rgba",
            name_calls,
            "_paint_one must derive the trace from the pixelData diff",
        )

    def test_trace_diff_fallback_only_for_erase_or_failed_diff(self):
        """The projection-capture fallback must be gated on erase strokes or
        a missing trace_path -- never run for the ordinary stroke."""
        source = self._function("_paint_strokes")
        dump = ast.dump(source)
        self.assertIn("erase", dump)
        self.assertIn("_save_projection", dump)  # fallback kept, gated above

    def test_capture_region_refreshes_before_saving(self):
        """A capture must never read a stale projection. With tracing off
        nothing refreshed, so AutoPainter's critic compared two identical
        images: the form_value_planes phase was rejected 60/60 with
        improvement ~0.00003 against a 0.001 gate and contributed no strokes.
        """
        func = self._function("_capture_region")
        called = self._called_attributes(func)
        self.assertIn("_settle", called)
        self.assertLess(called.index("_settle"), called.index("_save_projection"))

    def test_no_unguarded_scheduler_waits(self):
        """Document.waitForDone()/refreshProjection() end in
        KisImage::waitForDone, whose busy-wait broker raises a MODAL dialog
        after ~1 s (2026-09-17 backtrace, frames #9-#13) -- and df686fb's
        per-stroke waitForDone put that exposure back in the stroke loop.
        Every flush goes through _settle (tryBarrierLock polling). Allowed
        exceptions: _settle's own fallback for a binding without
        tryBarrierLock, document creation (setPixelData needs a real
        refresh, once per run), and update_layer's compositing-property
        branch, which AutoPainter never sends."""
        allowed = {"_settle", "_create_document", "_update_layer"}
        offenders = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.FunctionDef) and node.name not in allowed:
                called = {
                    child.func.attr
                    for child in ast.walk(node)
                    if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                }
                if called & {"waitForDone", "refreshProjection"}:
                    offenders.append(node.name)
        self.assertEqual(offenders, [])

    def test_bridge_wait_follows_the_client_budget(self):
        self.assertIn('self.headers.get("X-Krita-MCP-Timeout")', self.source)
        get_result = self._function("get_result")
        # a command the client gave up on must not run later
        self.assertIn("_pending", ast.dump(get_result))

    def test_documents_enter_batch_mode(self):
        """exportImage()/saveAs() consult the DOCUMENT's batch flag, not the
        application's. Krita.instance().setBatchmode(True) in setup() runs
        before any document exists, so without this the PNG export options
        dialog blocks the main thread forever -- observed live 2026-09-16 as a
        bridge_stall on export_document that no client timeout could clear.
        """
        self.assertIn("setBatchmode", self._called_attributes(self._function("_set_batchmode")))
        for name in ("_register_document", "_export_document", "_save_document"):
            self.assertIn(
                "_set_batchmode",
                self._called_attributes(self._function(name)),
                f"{name} must put the document in batch mode before it can raise a dialog",
            )

    def test_state_capture_actions_never_touch_the_projection(self):
        """get_state and get_node_state exist so a caller can check what the
        bridge/document/node actually contain without paying the deadlock
        risk of a projection-based capture. If either ever grows a
        refreshProjection()/waitForDone() call, that guarantee is gone."""
        for name in ("_get_state", "_get_node_state"):
            called = self._called_attributes(self._function(name))
            self.assertNotIn(
                "refreshProjection", called, f"{name} must stay projection-free"
            )
            self.assertNotIn("waitForDone", called, f"{name} must stay projection-free")

    def test_png_export_specifies_every_property(self):
        """Anything left unset is what Krita opens a modal dialog to ask."""
        source = self.source
        for prop in (
            "alpha", "compression", "indexed", "interlaced",
            "saveSRGBProfile", "forceSRGB", "transparencyFillcolor",
        ):
            self.assertIn(f'setProperty("{prop}"', source, f"PNG export must set {prop}")


class CloseDocumentSavePolicyContractTests(unittest.TestCase):
    """close_document must answer Krita's native "save changes?" dialog
    through an explicit save_policy instead of a modal that blocks accept()."""

    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.fn = next(
            node
            for node in ast.walk(cls.tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_close_document"
        )
        cls.texts = [
            ast.unparse(node)
            for node in ast.walk(cls.fn)
            if isinstance(node, (ast.Constant, ast.Compare, ast.If, ast.Raise, ast.Return))
        ]
        cls.blob = "\n".join(cls.texts)

    def test_policy_is_validated_before_any_krita_mutation(self):
        self.assertIn("'save', 'discard', 'cancel'", self.blob.replace('"', "'"))

    def test_cancel_policy_returns_unsaved_changes_instead_of_raising(self):
        self.assertIn("unsaved_changes", self.blob)
        self.assertIn("'closed': False", self.blob.replace('"', "'"))

    def test_save_policy_never_reaches_a_modal(self):
        # save-then-close must go through document.save()/saveAs(); a never-
        # saved document must refuse with unsaved_document_needs_path rather
        # than open Krita's Save As dialog on the main thread.
        self.assertIn("unsaved_document_needs_path", self.blob)
        src = self.source.split("def _close_document")[1].split("def _get_canvas_state")[0]
        self.assertIn("PATH_GUARD.resolve_write", src)
        self.assertIn("document.saveAs(str(path))", src)
        self.assertIn("document.save()", src)

    def test_get_canvas_state_is_read_only(self):
        fn = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_get_canvas_state"
        )
        called = [
            child.func.attr
            for child in ast.walk(fn)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
        ]
        self.assertNotIn("refreshProjection", called)
        self.assertNotIn("setModified", called)
        self.assertNotIn("close", called)

    def test_get_canvas_state_surfaces_the_active_document(self):
        self.assertIn("active_document_id", SOURCE_PATH.read_text(encoding="utf-8"))


class SeededTransactionContractTests(unittest.TestCase):
    """A candidate seeded with the target's paint, so smudge brushes (which
    sample only the layer they paint on) have paint to move. 2026-10-28:
    every k) Blender preset marked nothing on an empty candidate and smeared
    visibly once the ground was on the same layer."""

    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def _body(self, name):
        node = next(n for n in ast.walk(self.tree) if isinstance(n, ast.FunctionDef) and n.name == name)
        return ast.get_source_segment(self.source, node)

    def test_begin_duplicates_and_hides_the_target_when_seeded(self):
        body = self._body("_begin_transaction")
        self.assertIn('"seed"', body)
        self.assertIn("target.duplicate()", body)
        self.assertIn("target.setVisible(False)", body)
        self.assertIn('transaction["seed"]', body)

    def test_commit_of_a_seeded_candidate_replaces_the_target(self):
        body = self._body("_commit_transaction")
        self.assertIn('transaction.get("seed") == "target"', body)
        self.assertIn(".remove()", body)
        self.assertIn("setVisible(", body)

    def test_rollback_restores_the_hidden_target(self):
        self.assertIn("setVisible(", self._body("_rollback_internal"))

    def test_seeded_strokes_count_changed_pixels_not_alpha(self):
        self.assertIn("count_changed_pixels(", self._body("_paint_one"))

    def test_capabilities_advertise_the_seeds(self):
        self.assertIn('"transaction_seeds"', self.source)

    def test_paint_results_name_the_brush_for_the_command_log(self):
        self.assertIn('"brush_name"', self._body("_paint_one"))

    def test_the_target_is_removed_before_the_candidate_takes_its_name(self):
        body = self._body("_commit_transaction")
        self.assertLess(body.index("target.remove()"), body.index("candidate.setName(target_name)"))

    def test_a_target_can_have_only_one_open_seeded_transaction(self):
        body = self._body("_begin_transaction")
        self.assertIn("transaction_active", body)


class PatternFillContractTests(unittest.TestCase):
    def setUp(self):
        import ast
        self.source = SOURCE_PATH.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)

    def _function(self, name):
        import ast
        return next(n for n in ast.walk(self.tree) if isinstance(n, ast.FunctionDef) and n.name == name)

    def test_fill_layer_pattern_is_dispatched_and_settles(self):
        import ast
        self.assertIn('"fill_layer_pattern": self._fill_layer_pattern', self.source)
        body = ast.unparse(self._function("_fill_layer_pattern"))
        for needed in ('resources("pattern")', "setPixelData", "self._settle(document)", "widen_u8_to_u16",
                       "TRANSACTION_PREFIX", "colorDepth()"):
            self.assertIn(needed.replace('"', "'"), body.replace('"', "'"), needed)
        self.assertNotIn("waitForDone", body)
        self.assertNotIn("refreshProjection", body)
