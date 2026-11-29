\\ Double-Entry Spot Trading Ledger on the freestanding WASM core.
\\
\\ State: [Phase Opened [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token]
\\   Phase   : loading | ready
\\   Opened  : bool (true once opening statement has been applied)
\\   Balances: [UsdBal BtcBal]
\\   Reserved: [UsdRes BtcRes]
\\   Journal : [UsdJrn BtcJrn] (double-entry net asset postings)
\\   Orders  : 2 bounded slots of [SlotStatus OrderId Side Price Remaining]
\\   Token   : monotonic durable checkpoint write token
\\
\\ Every mutating transition updates balances, reservations, orders, and journal
\\ atomically and emits a single-row durable checkpoint write to key 0.

(define ledger.empty-orders
  -> [[free 0 buy 0 0] [free 0 buy 0 0]])

(define ledger.init
  _ _ -> [loading false [0 0] [0 0] [0 0] (ledger.empty-orders) 0])

(define ledger.step
  _ [restart] -> [(ledger.init 0 0) [[read 0 0]]]
  State [loaded _ _ Found Opened UsdBal BtcBal UsdRes BtcRes UsdJrn BtcJrn
         S0 Id0 Side0 P0 Q0 S1 Id1 Side1 P1 Q1] ->
    [(ledger.load State Found Opened
       [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn]
       [[S0 Id0 Side0 P0 Q0] [S1 Id1 Side1 P1 Q1]]) []]
  State [written _] -> [State []]
  State [opening Req Usd Btc] -> (ledger.opening State Req Usd Btc)
  State [admit Req Oid Side Price Qty] -> (ledger.admit State Req Oid Side Price Qty)
  State [fill Req Oid FillPrice FillQty] -> (ledger.fill State Req Oid FillPrice FillQty)
  State [cancel Req Oid] -> (ledger.cancel State Req Oid)
  State [adjust Req Asset Delta] -> (ledger.adjust State Req Asset Delta))

\\ ---- crash recovery from durable checkpoint row (key 0)

(define ledger.load
  [_ _ _ _ _ _ Token] 1 Opened Balances Reserved Journal Orders ->
    [ready Opened Balances Reserved Journal Orders (+ Token 1)]
  [_ _ _ _ _ _ Token] _ _ _ _ _ _ ->
    [ready false [0 0] [0 0] [0 0] (ledger.empty-orders) (+ Token 1)])

(define ledger.commit
  [Phase Opened [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn]
   [[S0 Id0 Side0 P0 Q0] [S1 Id1 Side1 P1 Q1]] Token] Req Status Val ->
    (let Next (+ Token 1)
      [[Phase Opened [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn]
        [[S0 Id0 Side0 P0 Q0] [S1 Id1 Side1 P1 Q1]] Next]
       [[write Next 0 Opened UsdBal BtcBal UsdRes BtcRes UsdJrn BtcJrn
         S0 Id0 Side0 P0 Q0 S1 Id1 Side1 P1 Q1]
        [reply Req Status Val]]]))

\\ ---- opening statement (required before cash adjustments or orders)

(define ledger.opening
  [loading | Rest] Req _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready true | Rest] Req _ _ -> [[ready true | Rest] [[reply Req already_opened 0]]]
  [ready false Balances Reserved [UsdJrn BtcJrn] Orders Token] Req Usd Btc ->
    (if (and (>= Usd 0) (>= Btc 0))
        (ledger.commit
          [ready true [Usd Btc] Reserved [(+ UsdJrn Usd) (+ BtcJrn Btc)] Orders Token]
          Req ok Usd)
        [[ready false Balances Reserved [UsdJrn BtcJrn] Orders Token]
         [[reply Req rejected 0]]]))

\\ ---- authorized cash adjustment (rejected before opening statement)

(define ledger.adjust
  [loading | Rest] Req _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready false | Rest] Req _ _ -> [[ready false | Rest] [[reply Req not_opened 0]]]
  [ready Opened [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token] Req usd Delta ->
    (let NewUsd (+ UsdBal Delta)
      (if (>= NewUsd UsdRes)
          (ledger.commit
            [ready Opened [NewUsd BtcBal] [UsdRes BtcRes] [(+ UsdJrn Delta) BtcJrn] Orders Token]
            Req ok Delta)
          [[ready Opened [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token]
           [[reply Req insufficient 0]]]))
  [ready Opened [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token] Req btc Delta ->
    (let NewBtc (+ BtcBal Delta)
      (if (>= NewBtc BtcRes)
          (ledger.commit
            [ready Opened [UsdBal NewBtc] [UsdRes BtcRes] [UsdJrn (+ BtcJrn Delta)] Orders Token]
            Req ok Delta)
          [[ready Opened [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token]
           [[reply Req insufficient 0]]]))
  State Req _ _ -> [State [[reply Req rejected 0]]])

\\ ---- order table helpers (bounded 2-slot table)

(define ledger.find-order
  _ [] _ -> -1
  Oid [[open Oid _ _ _] | _] Slot -> Slot
  Oid [_ | Orders] Slot -> (ledger.find-order Oid Orders (+ Slot 1)))

(define ledger.free-slot
  [] _ -> -1
  [[free _ _ _ _] | _] Slot -> Slot
  [_ | Orders] Slot -> (ledger.free-slot Orders (+ Slot 1)))

(define ledger.get-order
  0 [Order | _] -> Order
  N [_ | Orders] -> (ledger.get-order (- N 1) Orders))

(define ledger.put-order
  0 Order [_ | Orders] -> [Order | Orders]
  N Order [Old | Orders] -> [Old | (ledger.put-order (- N 1) Order Orders)])

\\ ---- order admission with available-balance reservation check

(define ledger.admit
  [loading | Rest] Req _ _ _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready false | Rest] Req _ _ _ _ -> [[ready false | Rest] [[reply Req not_opened 0]]]
  [ready true Balances Reserved Journal Orders Token] Req Oid Side Price Qty ->
    (if (not (and (> Oid 0) (and (> Price 0) (> Qty 0))))
        [[ready true Balances Reserved Journal Orders Token] [[reply Req rejected Oid]]]
        (if (not (= (ledger.find-order Oid Orders 0) -1))
            [[ready true Balances Reserved Journal Orders Token] [[reply Req duplicate Oid]]]
            (ledger.admit-slot
              (ledger.free-slot Orders 0)
              [ready true Balances Reserved Journal Orders Token]
              Req Oid Side Price Qty))))

(define ledger.admit-slot
  -1 State Req Oid _ _ _ -> [State [[reply Req full Oid]]]
  Slot [ready true [UsdBal BtcBal] [UsdRes BtcRes] Journal Orders Token] Req Oid buy Price Qty ->
    (let Notional (* Price Qty)
      (if (<= Notional (- UsdBal UsdRes))
          (ledger.commit
            [ready true [UsdBal BtcBal] [(+ UsdRes Notional) BtcRes] Journal
             (ledger.put-order Slot [open Oid buy Price Qty] Orders) Token]
            Req ok Oid)
          [[ready true [UsdBal BtcBal] [UsdRes BtcRes] Journal Orders Token]
           [[reply Req insufficient Oid]]]))
  Slot [ready true [UsdBal BtcBal] [UsdRes BtcRes] Journal Orders Token] Req Oid sell Price Qty ->
    (if (<= Qty (- BtcBal BtcRes))
        (ledger.commit
          [ready true [UsdBal BtcBal] [UsdRes (+ BtcRes Qty)] Journal
           (ledger.put-order Slot [open Oid sell Price Qty] Orders) Token]
          Req ok Oid)
        [[ready true [UsdBal BtcBal] [UsdRes BtcRes] Journal Orders Token]
         [[reply Req insufficient Oid]]])
  _ State Req Oid _ _ _ -> [State [[reply Req rejected Oid]]])

\\ ---- fill execution: atomic balance, reservation, order, and journal update

(define ledger.fill
  [loading | Rest] Req _ _ _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready false | Rest] Req _ _ _ -> [[ready false | Rest] [[reply Req not_opened 0]]]
  [ready true Balances Reserved Journal Orders Token] Req Oid FillPrice FillQty ->
    (if (not (and (> FillPrice 0) (> FillQty 0)))
        [[ready true Balances Reserved Journal Orders Token] [[reply Req bad_fill Oid]]]
        (ledger.fill-slot
          (ledger.find-order Oid Orders 0)
          [ready true Balances Reserved Journal Orders Token]
          Req Oid FillPrice FillQty)))

(define ledger.fill-slot
  -1 State Req Oid _ _ -> [State [[reply Req unknown_order Oid]]]
  Slot [ready true Balances Reserved Journal Orders Token] Req Oid FillPrice FillQty ->
    (ledger.apply-fill
      Slot (ledger.get-order Slot Orders)
      [ready true Balances Reserved Journal Orders Token]
      Req Oid FillPrice FillQty))

(define ledger.apply-fill
  Slot [open Oid buy LimitPrice Rem]
  [ready true [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token]
  Req Oid FillPrice FillQty ->
    (if (or (> FillQty Rem) (> FillPrice LimitPrice))
        [[ready true [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token]
         [[reply Req bad_fill Oid]]]
        (let NewRem (- Rem FillQty)
          (let FillNotional (* FillPrice FillQty)
            (let ReleaseUsd (* LimitPrice FillQty)
              (let NewOrder (if (= NewRem 0) [free 0 buy 0 0] [open Oid buy LimitPrice NewRem])
                (ledger.commit
                  [ready true
                   [(- UsdBal FillNotional) (+ BtcBal FillQty)]
                   [(- UsdRes ReleaseUsd) BtcRes]
                   [(- UsdJrn FillNotional) (+ BtcJrn FillQty)]
                   (ledger.put-order Slot NewOrder Orders)
                   Token]
                  Req ok Oid))))))
  Slot [open Oid sell LimitPrice Rem]
  [ready true [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token]
  Req Oid FillPrice FillQty ->
    (if (or (> FillQty Rem) (< FillPrice LimitPrice))
        [[ready true [UsdBal BtcBal] [UsdRes BtcRes] [UsdJrn BtcJrn] Orders Token]
         [[reply Req bad_fill Oid]]]
        (let NewRem (- Rem FillQty)
          (let FillNotional (* FillPrice FillQty)
            (let NewOrder (if (= NewRem 0) [free 0 buy 0 0] [open Oid sell LimitPrice NewRem])
              (ledger.commit
                [ready true
                 [(+ UsdBal FillNotional) (- BtcBal FillQty)]
                 [UsdRes (- BtcRes FillQty)]
                 [(+ UsdJrn FillNotional) (- BtcJrn FillQty)]
                 (ledger.put-order Slot NewOrder Orders)
                 Token]
                Req ok Oid)))))
  _ _ State Req Oid _ _ -> [State [[reply Req bad_fill Oid]]])

\\ ---- order cancellation: release reservation and free slot atomically

(define ledger.cancel
  [loading | Rest] Req _ -> [[loading | Rest] [[reply Req not_ready 0]]]
  [ready false | Rest] Req _ -> [[ready false | Rest] [[reply Req not_opened 0]]]
  [ready true Balances Reserved Journal Orders Token] Req Oid ->
    (ledger.cancel-slot
      (ledger.find-order Oid Orders 0)
      [ready true Balances Reserved Journal Orders Token]
      Req Oid))

(define ledger.cancel-slot
  -1 State Req Oid -> [State [[reply Req unknown_order Oid]]]
  Slot [ready true Balances Reserved Journal Orders Token] Req Oid ->
    (ledger.apply-cancel
      Slot (ledger.get-order Slot Orders)
      [ready true Balances Reserved Journal Orders Token]
      Req Oid))

(define ledger.release-res
  [UsdRes BtcRes] buy Price Rem -> [(- UsdRes (* Price Rem)) BtcRes]
  [UsdRes BtcRes] sell _ Rem -> [UsdRes (- BtcRes Rem)])

(define ledger.apply-cancel
  Slot [open Oid Side Price Rem]
  [ready true Balances Reserved Journal Orders Token]
  Req Oid ->
    (ledger.commit
      [ready true Balances (ledger.release-res Reserved Side Price Rem) Journal
       (ledger.put-order Slot [free 0 buy 0 0] Orders) Token]
      Req ok Oid)
  _ _ State Req Oid -> [State [[reply Req unknown_order Oid]]])
