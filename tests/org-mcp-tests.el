;;; org-mcp-tests.el --- ert tests for org-mcp.el -*- lexical-binding: t; -*-

;; Run inside the live Emacs (org-roam already loaded), e.g.:
;;   emacsclient -e '(progn (load-file "~/code/org-mcp/org-mcp.el")
;;                          (load-file "~/code/org-mcp/tests/org-mcp-tests.el")
;;                          (ert-run-tests-batch "org-mcp"))'
;;
;; These focus on the confinement gate and the dispatch error contract — the
;; parts that must never regress for safety. Tool round-trips (create -> search
;; -> backlink) are exercised live against the real KB via tests/smoke.sh.

(require 'ert)
(require 'org-mcp)

(ert-deftest org-mcp-confine-accepts-inside-root ()
  (let ((f (expand-file-name "inbox.org" org-directory)))
    (should (org-mcp--confine f))))

(ert-deftest org-mcp-confine-rejects-traversal ()
  (should-error
   (org-mcp--confine (expand-file-name "../../etc/passwd" org-roam-directory))))

(ert-deftest org-mcp-confine-rejects-absolute-outside ()
  (should-error (org-mcp--confine "/etc/passwd")))

(ert-deftest org-mcp-confine-write-rejects-non-org ()
  (should-error
   (org-mcp--confine-write (expand-file-name "notes.txt" org-directory))))

(ert-deftest org-mcp-dispatch-unknown-tool-returns-error-json ()
  (let ((out (json-parse-string (org-mcp-dispatch "bogus" "{}")
                                :object-type 'alist)))
    (should (alist-get 'error out))))

(ert-deftest org-mcp-edit-node-body-requires-content ()
  ;; Content is validated before the id lookup, so this needs no real node.
  (let ((out (json-parse-string
              (org-mcp-dispatch "org_edit_node_body" "{\"id\":\"x\"}")
              :object-type 'alist)))
    (should (alist-get 'error out))))

(ert-deftest org-mcp-edit-node-body-rejects-bad-operation ()
  ;; Operation is validated before the id lookup, so a dummy id is fine.
  (let ((out (json-parse-string
              (org-mcp-dispatch
               "org_edit_node_body"
               "{\"id\":\"x\",\"content\":\"hi\",\"operation\":\"frobnicate\"}")
              :object-type 'alist)))
    (should (string-match-p "operation" (alist-get 'error out)))))

(ert-deftest org-mcp-edit-node-body-rejects-whitespace-content ()
  ;; Whitespace-only content must not pass the guard and silently empty a body.
  (let ((out (json-parse-string
              (org-mcp-dispatch "org_edit_node_body"
                                "{\"id\":\"x\",\"content\":\"   \\n\\n\"}")
              :object-type 'alist)))
    (should (string-match-p "content" (alist-get 'error out)))))

(ert-deftest org-mcp-edit-node-body-rejects-heading-content ()
  ;; Content that would parse as a heading must be refused, not silently inserted.
  (let ((out (json-parse-string
              (org-mcp-dispatch "org_edit_node_body"
                                "{\"id\":\"x\",\"content\":\"note\\n* sneaky\"}")
              :object-type 'alist)))
    (should (string-match-p "heading" (alist-get 'error out)))))

(ert-deftest org-mcp-find-tasks-heading-locates-exact-title ()
  ;; Drives child-placement in org_capture_todo: a new TODO is filed under the
  ;; "Tasks" heading only when this finds it, with the right outline level.
  (with-temp-buffer
    (org-mode)
    (insert "* Tasks\n** TODO existing\n* Archive  :ARCHIVE:\n")
    (let ((hit (org-mcp--find-tasks-heading)))
      (should hit)
      (should (= 1 (nth 1 hit)))             ; level of "* Tasks"
      (should (= (point-min) (nth 0 hit))))))

(ert-deftest org-mcp-find-tasks-heading-nil-without-tasks ()
  ;; No "Tasks" heading -> capture falls back to appending at end of file.
  (with-temp-buffer
    (org-mode)
    (insert "* Project\n** TODO existing\n* Tasks for later\n")  ; substring, not exact
    (should-not (org-mcp--find-tasks-heading))))

(ert-deftest org-mcp-find-tasks-heading-allows-statistics-cookie ()
  ;; "* Tasks [0/7]  :project:" is how org renders a Tasks heading with a
  ;; progress cookie; it must still be the capture target (it used to fall
  ;; through to end-of-file, filing the TODO after an :ARCHIVE: tree).
  (dolist (heading '("* Tasks [0/7]                    :project:"
                     "* Tasks [42%]"
                     "* Tasks [/]  :project:"
                     "** Tasks [3/3]"))
    (with-temp-buffer
      (org-mode)
      (insert "* Overview\n" heading "\n** TODO existing\n* Archive  :ARCHIVE:\n")
      (let ((hit (org-mcp--find-tasks-heading)))
        (should hit)
        (should (= (if (string-prefix-p "** " heading) 2 1) (nth 1 hit)))
        (should (string-prefix-p heading
                                 (buffer-substring (nth 0 hit) (line-end-position 2))))))))

(ert-deftest org-mcp-find-tasks-heading-rejects-cookie-lookalikes ()
  ;; Only a statistics cookie may follow "Tasks" — not other words or brackets.
  (dolist (heading '("* Tasks for later [0/2]" "* Tasks [later]" "* Tasks[0/7]"))
    (with-temp-buffer
      (org-mode)
      (insert heading "\n")
      (should-not (org-mcp--find-tasks-heading)))))

(ert-deftest org-mcp-capture-todo-files-under-cookie-tasks-heading ()
  ;; End to end in a temp file inside the roam root: the new TODO becomes the
  ;; last child of "* Tasks [0/1]", not a top-level heading after * Archive.
  ;; after-save-hook is cleared so the user's own save hooks (auto-commit,
  ;; roam autosync, …) never fire on this throwaway file.
  (let* ((after-save-hook nil)
         (file (make-temp-file (expand-file-name "org-mcp-test-" org-directory) nil ".org"))
         (rel (file-relative-name file org-directory)))
    (unwind-protect
        (progn
          (with-temp-file file
            (insert "* Tasks [0/1]  :project:\n** TODO existing\n* Archive  :ARCHIVE:\n"))
          (org-mcp-dispatch "org_capture_todo"
                            (json-encode `((text . "new one") (target . ,rel))))
          (with-current-buffer (find-file-noselect file)
            (revert-buffer t t t)
            (goto-char (point-min))
            (should (re-search-forward "^\\*\\* TODO new one" nil t))
            (should (< (point) (save-excursion (goto-char (point-min))
                                               (re-search-forward "^\\* Archive")
                                               (point))))))
      (let ((b (get-file-buffer file))) (when b (with-current-buffer b (set-buffer-modified-p nil)) (kill-buffer b)))
      (delete-file file))))

(ert-deftest org-mcp-clean-tags-sanitizes-illegal-chars ()
  ;; Hyphens/spaces/dots in a tag silently break org tag parsing, so the
  ;; server must map them to the legal set before writing them to a file.
  (should (equal '("levive" "rag" "d_008" "D_008")
                 (org-mcp--clean-tags '("levive" "rag" "d-008" "D-008"))))
  (should (equal '("a_b" "c_d") (org-mcp--clean-tags '("a b" "c.d"))))
  ;; Empties (incl. an all-illegal tag collapsing to "") are dropped.
  (should (equal '("ok") (org-mcp--clean-tags '("ok" "")))))

(ert-deftest org-mcp-rename-heading-requires-title ()
  ;; Title is validated before the id lookup, so this needs no real node.
  (let ((out (json-parse-string
              (org-mcp-dispatch "org_rename_heading" "{\"id\":\"x\",\"title\":\"   \"}")
              :object-type 'alist)))
    (should (string-match-p "title" (alist-get 'error out)))))

(ert-deftest org-mcp-rename-heading-rejects-multiline ()
  ;; A heading is one line; a newline in the title must be refused, not written.
  (let ((out (json-parse-string
              (org-mcp-dispatch "org_rename_heading"
                                "{\"id\":\"x\",\"title\":\"two\\nlines\"}")
              :object-type 'alist)))
    (should (string-match-p "single line" (alist-get 'error out)))))

(defmacro org-mcp-tests--with-todo (&rest body)
  "Run BODY at the first heading of a temp Org buffer using Kjetil's keywords."
  `(with-temp-buffer
     (let ((org-todo-keywords
            '((sequence "NEXT(n)" "TODO(t)" "WAITING(w@/!)" "SOMEDAY(s)"
                        "|" "DONE(d!)" "CANCELLED(c@)")))
           (org-log-into-drawer t)
           (org-log-done 'time)
           (post-command-hook nil))
       (insert "* TODO Item\n:PROPERTIES:\n:ID:       t-1\n:END:\nBody.\n")
       (org-mode)
       (goto-char (point-min))
       ,@body)))

(ert-deftest org-mcp-set-state-never-queues-a-note-prompt ()
  ;; WAITING(w@) would otherwise leave `org-add-log-note' on post-command-hook,
  ;; which pops a note buffer at the user's next keystroke in the live Emacs.
  (org-mcp-tests--with-todo
   (org-mcp--set-state "WAITING" "Julia: signed SOW")
   (should-not (memq 'org-add-log-note post-command-hook))
   (should (equal "WAITING" (org-get-todo-state)))
   (should (string-match-p
            "- State \"WAITING\" +from \"TODO\" +\\[[0-9-]+ [^]]+\\] \\\\\\\\\n +Julia: signed SOW"
            (buffer-string)))))

(ert-deftest org-mcp-set-state-done-keeps-closed-timestamp ()
  ;; Inhibiting Org's logging must not lose CLOSED (archive sweeps rely on it).
  (org-mcp-tests--with-todo
   (org-mcp--set-state "DONE")
   (should (equal "DONE" (org-get-todo-state)))
   (should (string-match-p "^CLOSED: \\[" (buffer-string)))
   (should (string-match-p ":LOGBOOK:\n- State \"DONE\" +from \"TODO\"" (buffer-string)))
   (should-not (memq 'org-add-log-note post-command-hook))))

(ert-deftest org-mcp-set-state-same-state-logs-nothing ()
  (org-mcp-tests--with-todo
   (org-mcp--set-state "TODO")
   (should-not (string-match-p ":LOGBOOK:" (buffer-string)))))

(ert-deftest org-mcp-dispatch-search-returns-json-array ()
  ;; Empty query matches everything; result must be valid JSON (a vector).
  (let ((out (json-parse-string
              (org-mcp-dispatch "org_search" "{\"query\":\"\",\"max_results\":1}")
              :array-type 'list)))
    (should (listp out))))

(provide 'org-mcp-tests)
;;; org-mcp-tests.el ends here
