-- SQL INSERT statements for trades table
-- Account: marc (ID: 33)
-- Date Range: 2026-01-24T10:55:45 to 2026-01-29T01:55:45
-- Generated: 2026-01-29 10:58:02

-- Rules:
--   price = NULL (not provided by API)
--   pnl = sum of all trades within that day (same date_closed)
--   closed_positions = count of all trades within the same ticker and date

INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (33, 'BTCUSD', NULL, -0.07, NULL, 1, '2026-01-26', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (33, 'GOLD', NULL, -16.62, NULL, 16, '2026-01-27', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (33, 'GOLD', NULL, 372.25, NULL, 25, '2026-01-29', '00:00:00', NOW());