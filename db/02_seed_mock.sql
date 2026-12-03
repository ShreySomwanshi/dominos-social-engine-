-- =============================================================================
-- Mock Seed Data for Local Trial Development (Before Client Keys Arrive)
-- =============================================================================

-- 12 Swiss Public Watchlist Accounts (6 Instagram + 6 TikTok)
INSERT INTO watchlist_accounts (platform, handle, account_url, category, baseline_views, baseline_eng) VALUES
('instagram', 'dominos_ch',                 'https://www.instagram.com/dominos_ch/',                 'brand_self', 0, 0),
('instagram', 'diecipizza',                 'https://www.instagram.com/diecipizza/',                 'competitor', 0, 0),
('instagram', 'pizzeria_ristorante_molino', 'https://www.instagram.com/pizzeria_ristorante_molino/', 'competitor', 0, 0),
('instagram', 'luigiarestaurant',           'https://www.instagram.com/luigiarestaurant/',           'competitor', 0, 0),
('instagram', 'luigia_pizzeria',            'https://www.instagram.com/luigia_pizzeria/',            'competitor', 0, 0),
('instagram', 'pizzanationzurich',          'https://www.instagram.com/pizzanationzurich/',          'competitor', 0, 0),
('tiktok',    'diecipizza',                 'https://www.tiktok.com/@diecipizza',                    'competitor', 0, 0),
('tiktok',    'diecipizza_fr',              'https://www.tiktok.com/@diecipizza_fr',                 'competitor', 0, 0),
('tiktok',    'luigia_restaurant',          'https://www.tiktok.com/@luigia_restaurant',             'competitor', 0, 0),
('tiktok',    'santaluciaschweiz',          'https://www.tiktok.com/@santaluciaschweiz',             'competitor', 0, 0),
('tiktok',    'justeat_switzerland',        'https://www.tiktok.com/@justeat_switzerland',           'competitor', 0, 0),
('tiktok',    'burgerking_ch',              'https://www.tiktok.com/@burgerking_ch',                 'competitor', 0, 0)
ON CONFLICT (platform, handle) DO NOTHING;

-- 5 Approved Product/Offer Records (Includes 1 intentionally expired/incomplete record to test the blocker!)
INSERT INTO brand_guardrails (
    product_code, product_name, price_chf, promo_terms, valid_from, valid_until,
    disclaimer_en, disclaimer_fr, disclaimer_de, is_active
) VALUES
(
    'CH_MEAL_DUO_2026',
    'Swiss Duo Deal (2 Medium Pizzas + 1 Side)',
    29.90,
    'Valid online and via app only. Classic & Signature pizzas included.',
    '2026-11-01',
    '2026-12-31',
    'Valid at participating Domino''s Switzerland stores. Cannot be combined with other offers.',
    'Valable dans les magasins Domino''s Suisse participants. Non cumulable avec d''autres offres.',
    'Gültig in teilnehmenden Domino''s Schweiz Filialen. Nicht mit anderen Angeboten kumulierbar.',
    TRUE
),
(
    'CH_LUNCH_CARRYOUT',
    'Lunch Carry-Out Medium Pizza',
    12.50,
    'Monday to Friday, 11:00–14:00, carry-out only.',
    '2026-11-01',
    '2026-12-31',
    'Carry-out only at participating Swiss stores. Extra toppings charged separately.',
    'À l''emporter uniquement dans les magasins suisses participants. Suppléments facturés en sus.',
    'Nur bei Abholung in teilnehmenden Schweizer Filialen. Zusätzliche Beläge gegen Aufpreis.',
    TRUE
),
(
    'CH_RACLETTE_LTD',
    'Winter Alpine Raclette Pizza (Limited Edition)',
    24.90,
    'Available for a limited winter season while stocks last.',
    '2026-11-15',
    '2027-01-31',
    'Contains dairy (Swiss raclette cheese) and gluten. Allergen info at dominos.ch.',
    'Contient des produits laitiers (fromage à raclette suisse) et du gluten. Infos allergènes sur dominos.ch.',
    'Enthält Milchprodukte (Schweizer Raclette-Käse) und Gluten. Allergeninfos auf dominos.ch.',
    TRUE
),
(
    'CH_LAVA_CAKE_ADDON',
    'Hot Chocolate Lava Cake Add-On',
    6.90,
    'Add to any pizza order above CHF 18.00.',
    '2026-11-01',
    '2026-12-31',
    'Minimum delivery order applies. Subject to store availability.',
    'Commande minimum de livraison applicable. Selon disponibilité en magasin.',
    'Mindestbestellwert für Lieferung gilt. Je nach Verfügbarkeit in der Filiale.',
    TRUE
),
(
    'CH_EXPIRED_TEST_OFFER',
    'Autumn Flash Deal (Test Blocker Record)',
    15.00,
    'Test record intentionally expired and missing DE disclaimer to verify guardrail blocking.',
    '2026-09-01',
    '2026-10-15',
    'Expired test offer.',
    'Offre test expirée.',
    NULL,
    TRUE
)
ON CONFLICT (product_code) DO NOTHING;
