BEGIN;
INSERT INTO retail.coverage VALUES
    ('north', '2025-04-01', '2025-06-30'),
    ('south', '2025-04-01', '2025-06-30');

WITH cohorts(tenant, category, delivered_on, deliveries, returned) AS (VALUES
    ('north', 'Peripherals', DATE '2025-04-30', 4, 1),
    ('north', 'Audio',       DATE '2025-04-10', 4, 1),
    ('north', 'Peripherals', DATE '2025-05-01', 4, 3),
    ('north', 'Audio',       DATE '2025-05-10', 4, 2),
    ('north', 'Displays',    DATE '2025-05-31', 2, 0),
    ('south', 'Peripherals', DATE '2025-04-30', 4, 1),
    ('south', 'Audio',       DATE '2025-04-10', 4, 2),
    ('south', 'Peripherals', DATE '2025-05-01', 4, 0),
    ('south', 'Audio',       DATE '2025-05-10', 4, 3)
)
INSERT INTO retail.deliveries (tenant, category, delivered_on, returned_on)
SELECT tenant, category, delivered_on,
    CASE WHEN order_number <= returned THEN delivered_on + 30
         WHEN order_number = returned + 1 THEN delivered_on + 31 END
FROM cohorts CROSS JOIN LATERAL generate_series(1, deliveries) AS orders(order_number);

INSERT INTO retail.policy_revision VALUES
    ('north', 'return-window', 1, 'North return eligibility',
     'Customers can request a return on eligible products within 14 days of delivery.', '2025-01-01', '2025-05-15'),
    ('north', 'return-window', 2, 'North return eligibility',
     'Customers can request a return on eligible products within 30 days of delivery.', '2025-05-15', NULL),
    ('south', 'return-window', 1, 'South return eligibility',
     'Customers can request a return on eligible products within 21 days of delivery.', '2025-01-01', NULL),
    ('north', 'return-labels', 1, 'North return labels',
     'Use the designated carrier for returns. Download a label and schedule a pickup.', '2025-01-01', NULL),
    ('south', 'return-labels', 1, 'South return labels',
     'Print a shipping label or ask a store to accept your return parcel.', '2025-01-01', NULL),
    ('north', 'warranty', 1, 'North product warranty',
     'The warranty covers manufacturing defects for one year.', '2025-01-01', NULL);
COMMIT;
