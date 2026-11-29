\\ Executable lease-ownership invariants.
\\
\\ Each state invariant receives World = [Up States Disks] and checks BOTH every
\\ live node's in-memory state AND every durable checkpoint row on disk.
\\ State  : [Phase Slots Now [TookAt Prior] Token]
\\ Row    : [Key Now S0 K0 O0 B0 I0 R0 C0 S1 ...] (the write minus its token)

\\ ---- inv.single-live-owner: one active owner per tuple; no takeover before the
\\ prior effective deadline (the audit records Now and the deadline at takeover)

(define inv.dup-active?
  active K active K -> true
  _ _ _ _ -> false)

(define inv.state-single?
  down -> true
  [_ [[S0 K0 _ _ _ _ _] [S1 K1 _ _ _ _ _]] _ [TookAt Prior] _] ->
    (and (not (inv.dup-active? S0 K0 S1 K1)) (>= TookAt Prior)))

(define inv.row-single?
  [_ _ S0 K0 _ _ _ _ _ S1 K1 _ _ _ _ _] -> (not (inv.dup-active? S0 K0 S1 K1)))

(define inv.all-states-single?
  [] -> true
  [S | Rest] -> (and (inv.state-single? S) (inv.all-states-single? Rest)))

(define inv.all-rows-single?
  [] -> true
  [R | Rest] -> (and (inv.row-single? R) (inv.all-rows-single? Rest)))

(define inv.all-disks-single?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-single? Rows) (inv.all-disks-single? Disks)))

(define inv.single-live-owner
  [_ States Disks] -> (and (inv.all-states-single? States) (inv.all-disks-single? Disks)))

\\ ---- inv.recovered-deadline-covers: any recovered deadline covers both the idle
\\ and reservation deadlines

(define inv.covers?
  Idle Resv Recov -> (or (= Recov 0) (and (>= Recov Idle) (>= Recov Resv))))

(define inv.slot-covers?
  [_ _ _ _ Idle Resv Recov] -> (inv.covers? Idle Resv Recov))

(define inv.state-covers?
  down -> true
  [_ [S0 S1] _ _ _] -> (and (inv.slot-covers? S0) (inv.slot-covers? S1)))

(define inv.row-covers?
  [_ _ _ _ _ _ I0 R0 C0 _ _ _ _ I1 R1 C1] ->
    (and (inv.covers? I0 R0 C0) (inv.covers? I1 R1 C1)))

(define inv.all-states-covers?
  [] -> true
  [S | Rest] -> (and (inv.state-covers? S) (inv.all-states-covers? Rest)))

(define inv.all-rows-covers?
  [] -> true
  [R | Rest] -> (and (inv.row-covers? R) (inv.all-rows-covers? Rest)))

(define inv.all-disks-covers?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-covers? Rows) (inv.all-disks-covers? Disks)))

(define inv.recovered-deadline-covers
  [_ States Disks] -> (and (inv.all-states-covers? States) (inv.all-disks-covers? Disks)))
