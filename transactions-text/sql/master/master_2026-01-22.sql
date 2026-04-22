-- SQL INSERT statements for trades table
-- Account: master (ID: 1)
-- Date Range: 2026-01-22T10:55:45 to 2026-01-28T23:55:45
-- Generated: 2026-01-29 10:56:26

-- Rules:
--   price = NULL (not provided by API)
--   pnl = sum of all trades within that day (same date_closed)
--   closed_positions = count of all trades within the same ticker and date

INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'AAPL', NULL, -8.72, NULL, 5, '2026-01-27', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'AAPL', NULL, -0.82, NULL, 1, '2026-01-28', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'BTCUSD', NULL, -0.60, NULL, 2, '2026-01-22', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'BTCUSD', NULL, -0.65, NULL, 1, '2026-01-23', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'BTCUSD', NULL, -1.15, NULL, 3, '2026-01-24', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'BTCUSD', NULL, 7.28, NULL, 15, '2026-01-25', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'BTCUSD', NULL, -0.76, NULL, 2, '2026-01-26', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'BTCUSD', NULL, -1.89, NULL, 4, '2026-01-27', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'GOLD', NULL, 0.63, NULL, 1, '2026-01-26', '00:00:00', NOW());
INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) VALUES (1, 'GOLD', NULL, -12.96, NULL, 20, '2026-01-27', '00:00:00', NOW());