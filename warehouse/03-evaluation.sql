BEGIN;
-- Only add deliveries for newly created evaluation tenants, so this can be applied again.
WITH new_tenants AS (
    INSERT INTO retail.coverage VALUES
        ('eval-cutover', '2025-04-01', '2025-06-30'),
        ('eval-gap', '2025-04-01', '2025-06-30'),
        ('eval-no-policy', '2025-04-01', '2025-06-30'),
        ('eval-empty', '2025-04-01', '2025-06-30')
    ON CONFLICT DO NOTHING RETURNING tenant
)
INSERT INTO retail.deliveries (tenant, category, delivered_on, returned_on)
SELECT tenant, 'Adapters', delivered_on, returned_on
FROM new_tenants CROSS JOIN (VALUES
    (DATE '2025-04-30', NULL::date),
    (DATE '2025-05-01', DATE '2025-05-31')
) AS deliveries(delivered_on, returned_on)
WHERE tenant <> 'eval-empty';

INSERT INTO retail.policy_revision VALUES
    ('eval-cutover', 'standard-returns', 1, 'Standard merchandise returns',
     'Customers can request a return on eligible products within 15 days of delivery.', '2025-01-01', '2025-05-31'),
    ('eval-cutover', 'standard-returns', 2, 'Standard merchandise returns',
     'Customers can request a return on eligible products within 45 days of delivery.', '2025-05-31', '2025-06-01'),
    ('eval-cutover', 'standard-returns', 3, 'Standard merchandise returns',
     'Customers can request a return on eligible products within 60 days of delivery.', '2025-06-01', NULL),
    ('eval-cutover', 'return-logistics', 1, 'Merchandise return shipping labels',
     'A prepaid merchandise return shipping label expires after 30 days. Generate a new label before carrier pickup.', '2025-01-01', NULL),
    ('eval-cutover', 'vendor-returns', 1, 'Supplier returns to vendor',
     'Warehouse teams may send defective inventory to the vendor within 30 days of receiving it.', '2025-01-01', NULL),
    ('eval-gap', 'standard-returns', 1, 'Standard merchandise returns',
     'Customers can request a return on eligible products within 10 days of delivery.', '2025-05-10', NULL),
    ('eval-no-policy', 'standard-returns', 1, 'Standard merchandise returns',
     'Customers can request a return on eligible products within 12 days of delivery.', '2025-01-01', '2025-04-30'),
    ('eval-no-policy', 'standard-returns', 2, 'Standard merchandise returns',
     'Customers can request a return on eligible products within 90 days of delivery.', '2025-06-01', NULL)
ON CONFLICT DO NOTHING;
COMMIT;
