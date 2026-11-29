\\ Executable accounting invariants for the double-entry spot trading ledger.
\\
\\ Each state invariant receives World = [Up States Disks] and checks BOTH
\\ every live node's in-memory state AND every durable checkpoint row on disk.

\\ ---- helpers

(define inv.sum-usd-res
  [] -> 0
  [[open _ buy Price Rem] | Orders] -> (+ (* Price Rem) (inv.sum-usd-res Orders))
  [_ | Orders] -> (inv.sum-usd-res Orders))

(define inv.sum-btc-res
  [] -> 0
  [[open _ sell _ Rem] | Orders] -> (+ Rem (inv.sum-btc-res Orders))
  [_ | Orders] -> (inv.sum-btc-res Orders))

\\ ---- inv.ledger-balanced: per-asset balances always equal journal totals

(define inv.state-balanced?
  down -> true
  [_ _ [UsdBal BtcBal] _ [UsdJrn BtcJrn] _ _] ->
    (and (= UsdBal UsdJrn) (= BtcBal BtcJrn)))

(define inv.row-balanced?
  [_ _ UsdBal BtcBal _ _ UsdJrn BtcJrn _ _ _ _ _ _ _ _ _ _] ->
    (and (= UsdBal UsdJrn) (= BtcBal BtcJrn)))

(define inv.all-states-balanced?
  [] -> true
  [S | Rest] -> (and (inv.state-balanced? S) (inv.all-states-balanced? Rest)))

(define inv.all-rows-balanced?
  [] -> true
  [R | Rest] -> (and (inv.row-balanced? R) (inv.all-rows-balanced? Rest)))

(define inv.all-disks-balanced?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-balanced? Rows) (inv.all-disks-balanced? Disks)))

(define inv.ledger-balanced
  [_ States Disks] ->
    (and (inv.all-states-balanced? States) (inv.all-disks-balanced? Disks)))

\\ ---- inv.reservations-match: aggregate reservations always equal sum of open order exposures

(define inv.state-res-match?
  down -> true
  [_ _ _ [UsdRes BtcRes] _ Orders _] ->
    (and (= UsdRes (inv.sum-usd-res Orders)) (= BtcRes (inv.sum-btc-res Orders))))

(define inv.row-res-match?
  [_ _ _ _ UsdRes BtcRes _ _ S0 Id0 Side0 P0 Q0 S1 Id1 Side1 P1 Q1] ->
    (let Orders [[S0 Id0 Side0 P0 Q0] [S1 Id1 Side1 P1 Q1]]
      (and (= UsdRes (inv.sum-usd-res Orders)) (= BtcRes (inv.sum-btc-res Orders)))))

(define inv.all-states-res?
  [] -> true
  [S | Rest] -> (and (inv.state-res-match? S) (inv.all-states-res? Rest)))

(define inv.all-rows-res?
  [] -> true
  [R | Rest] -> (and (inv.row-res-match? R) (inv.all-rows-res? Rest)))

(define inv.all-disks-res?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-res? Rows) (inv.all-disks-res? Disks)))

(define inv.reservations-match
  [_ States Disks] ->
    (and (inv.all-states-res? States) (inv.all-disks-res? Disks)))

\\ ---- inv.no-negative-available: available = balance - reserved >= 0 and reserved >= 0

(define inv.state-nonneg?
  down -> true
  [_ _ [UsdBal BtcBal] [UsdRes BtcRes] _ _ _] ->
    (and (>= UsdRes 0)
         (and (>= BtcRes 0)
              (and (>= UsdBal UsdRes) (>= BtcBal BtcRes)))))

(define inv.row-nonneg?
  [_ _ UsdBal BtcBal UsdRes BtcRes _ _ _ _ _ _ _ _ _ _ _ _] ->
    (and (>= UsdRes 0)
         (and (>= BtcRes 0)
              (and (>= UsdBal UsdRes) (>= BtcBal BtcRes)))))

(define inv.all-states-nonneg?
  [] -> true
  [S | Rest] -> (and (inv.state-nonneg? S) (inv.all-states-nonneg? Rest)))

(define inv.all-rows-nonneg?
  [] -> true
  [R | Rest] -> (and (inv.row-nonneg? R) (inv.all-rows-nonneg? Rest)))

(define inv.all-disks-nonneg?
  [] -> true
  [Rows | Disks] -> (and (inv.all-rows-nonneg? Rows) (inv.all-disks-nonneg? Disks)))

(define inv.no-negative-available
  [_ States Disks] ->
    (and (inv.all-states-nonneg? States) (inv.all-disks-nonneg? Disks)))
