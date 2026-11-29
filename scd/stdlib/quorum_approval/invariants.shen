\\ Executable invariants for the Document Desk quorum-approval node.
\\
\\ State invariants receive World = [Up States Disks] and check BOTH every live
\\ node's in-memory state AND every durable checkpoint row on disk.
\\ Trace invariants receive Steps = [[Kind Node Event Effects World] ...].

\\ ---- shared slot extractors

(define inv.row-docs
  [_ S0 D0 Q0 A0 R0 C0 E0 S1 D1 Q1 A1 R1 C1 E1] ->
    [[S0 D0 Q0 A0 R0 C0 E0] [S1 D1 Q1 A1 R1 C1 E1]])

\\ ---- inv.pending-no-delivery:
\\ A pending submission has zero terminal delivery intents (CloseDurable = false, DeliveredCount = 0).

(define inv.doc-pending-clean?
  [pending _ _ _ _ CloseDurable DeliveredCount] ->
    (and (= CloseDurable false) (= DeliveredCount 0))
  _ -> true)

(define inv.docs-pending-clean?
  [] -> true
  [D | Rest] -> (and (inv.doc-pending-clean? D) (inv.docs-pending-clean? Rest)))

(define inv.state-pending-clean?
  down -> true
  [_ Docs _ _ _] -> (inv.docs-pending-clean? Docs))

(define inv.all-states-pending-clean?
  [] -> true
  [S | Rest] -> (and (inv.state-pending-clean? S) (inv.all-states-pending-clean? Rest)))

(define inv.all-rows-pending-clean?
  [] -> true
  [R | Rest] -> (and (inv.docs-pending-clean? (inv.row-docs R)) (inv.all-rows-pending-clean? Rest)))

(define inv.all-disks-pending-clean?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-pending-clean? Rows) (inv.all-disks-pending-clean? Disks)))

(define inv.pending-no-delivery
  [_ States Disks] ->
    (and (inv.all-states-pending-clean? States) (inv.all-disks-pending-clean? Disks)))

\\ ---- inv.rejection-precedence:
\\ Any submission with Rejects > 0 is never approved.

(define inv.doc-rejection-ok?
  [Status _ _ _ Rejects _ _] ->
    (if (> Rejects 0) (not (= Status approved)) true))

(define inv.docs-rejection-ok?
  [] -> true
  [D | Rest] -> (and (inv.doc-rejection-ok? D) (inv.docs-rejection-ok? Rest)))

(define inv.state-rejection-ok?
  down -> true
  [_ Docs _ _ _] -> (inv.docs-rejection-ok? Docs))

(define inv.all-states-rejection-ok?
  [] -> true
  [S | Rest] -> (and (inv.state-rejection-ok? S) (inv.all-states-rejection-ok? Rest)))

(define inv.all-rows-rejection-ok?
  [] -> true
  [R | Rest] -> (and (inv.docs-rejection-ok? (inv.row-docs R)) (inv.all-rows-rejection-ok? Rest)))

(define inv.all-disks-rejection-ok?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-rejection-ok? Rows) (inv.all-disks-rejection-ok? Disks)))

(define inv.rejection-precedence
  [_ States Disks] ->
    (and (inv.all-states-rejection-ok? States) (inv.all-disks-rejection-ok? Disks)))

\\ ---- inv.terminal-single-delivery (trace invariant):
\\ A terminal submission has at most one terminal delivery intent across all retries
\\ and crashes/restarts, and DeliveredCount <= 1 in every live state and disk row.

(define inv.member?
  _ [] -> false
  X [X | _] -> true
  X [_ | Rest] -> (inv.member? X Rest))

(define inv.doc-count-ok?
  [_ _ _ _ _ _ DeliveredCount] -> (<= DeliveredCount 1))

(define inv.docs-count-ok?
  [] -> true
  [D | Rest] -> (and (inv.doc-count-ok? D) (inv.docs-count-ok? Rest)))

(define inv.state-count-ok?
  down -> true
  [_ Docs _ _ _] -> (inv.docs-count-ok? Docs))

(define inv.all-states-count-ok?
  [] -> true
  [S | Rest] -> (and (inv.state-count-ok? S) (inv.all-states-count-ok? Rest)))

(define inv.all-rows-count-ok?
  [] -> true
  [R | Rest] -> (and (inv.docs-count-ok? (inv.row-docs R)) (inv.all-rows-count-ok? Rest)))

(define inv.all-disks-count-ok?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-count-ok? Rows) (inv.all-disks-count-ok? Disks)))

(define inv.world-count-ok?
  [_ States Disks] ->
    (and (inv.all-states-count-ok? States) (inv.all-disks-count-ok? Disks)))

(define inv.check-effects-single
  [] Seen -> Seen
  [[reply 0 delivered DocId] | Rest] Seen ->
    (if (inv.member? DocId Seen)
        duplicate-delivery
        (inv.check-effects-single Rest [DocId | Seen]))
  [_ | Rest] Seen -> (inv.check-effects-single Rest Seen))

(define inv.walk-single-delivery
  [] _ -> true
  [[_ _ _ Effects World] | Steps] Seen ->
    (if (not (inv.world-count-ok? World))
        false
        (let NextSeen (inv.check-effects-single Effects Seen)
          (if (= NextSeen duplicate-delivery)
              false
              (inv.walk-single-delivery Steps NextSeen)))))

(define inv.terminal-single-delivery
  Steps -> (inv.walk-single-delivery Steps []))
