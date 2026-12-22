"""What each endpoint answers when requests do not overlap."""

KEY = {"Idempotency-Key": "order-1001"}
OTHER_KEY = {"Idempotency-Key": "order-1002"}

# (route, payload, extra headers, expected status), sent in order after a reset.
SEQUENCES = {
    "V01": [("/v1/inventory/purchase", {"product_id": 1, "qty": 1}, {}, 200), ("/v1/inventory/purchase", {"product_id": 1, "qty": 1}, {}, 409)],
    "V02": [("/v1/wallet/withdraw", {"wallet_id": 1, "amount": 60}, {}, 200), ("/v1/wallet/withdraw", {"wallet_id": 1, "amount": 60}, {}, 409)],
    "V03": [("/v1/wallet/transfer", {"from_id": 1, "to_id": 2, "amount": 60}, {}, 200), ("/v1/wallet/transfer", {"from_id": 1, "to_id": 2, "amount": 60}, {}, 409)],
    "V04": [("/v1/coupons/redeem", {"code": "WELCOME", "user_id": 1}, {}, 200), ("/v1/coupons/redeem", {"code": "WELCOME", "user_id": 2}, {}, 409)],
    "V05": [("/v1/giftcards/claim", {"card_id": 1, "amount": 60}, {}, 200), ("/v1/giftcards/claim", {"card_id": 1, "amount": 60}, {}, 409)],
    "V06": [("/v1/seats/book", {"seat_id": 1, "user_id": 1}, {}, 200), ("/v1/seats/book", {"seat_id": 1, "user_id": 2}, {}, 409)],
    "V07": [("/v1/reviews/like", {"review_id": 1, "user_id": 7}, {}, 200), ("/v1/reviews/like", {"review_id": 1, "user_id": 7}, {}, 409)],
    "V08": [("/v1/auth/otp-verify", {"challenge_id": 1, "code": "000000"}, {}, 401)] * 3
    + [("/v1/auth/otp-verify", {"challenge_id": 1, "code": "424242"}, {}, 429)],
    "V09": [("/v1/users/register", {"email": "a@example.com"}, {}, 200), ("/v1/users/register", {"email": "a@example.com"}, {}, 409)],
    "V10": [("/v1/api-keys/consume", {"key": "rb_test_key"}, {}, 200)] * 5 + [("/v1/api-keys/consume", {"key": "rb_test_key"}, {}, 429)],
    "V11": [("/v1/auctions/bid", {"auction_id": 1, "user_id": 1, "amount": 5}, {}, 200), ("/v1/auctions/bid", {"auction_id": 1, "user_id": 2, "amount": 3}, {}, 409)],
    "V12": [("/v1/referrals/claim", {"referrer_id": 1, "referee": f"f{i}@example.com"}, {}, 200) for i in range(3)]
    + [("/v1/referrals/claim", {"referrer_id": 1, "referee": "f3@example.com"}, {}, 409)],
    "V13": [("/v1/cache/counter", {"key": "views"}, {}, 200)] * 2,
    "V14": [("/v1/files/claim-slot", {"slot_id": 1, "claimant": "a"}, {}, 200), ("/v1/files/claim-slot", {"slot_id": 1, "claimant": "b"}, {}, 409)],
    "S01": [("/v1/safe/inventory/purchase", {"product_id": 1, "qty": 1}, {}, 200), ("/v1/safe/inventory/purchase", {"product_id": 1, "qty": 1}, {}, 409)],
    "S02": [("/v1/safe/wallet/withdraw", {"wallet_id": 1, "amount": 60}, {}, 200), ("/v1/safe/wallet/withdraw", {"wallet_id": 1, "amount": 60}, {}, 409)],
    "S03": [("/v1/safe/coupons/redeem", {"code": "WELCOME", "user_id": 1}, {}, 200), ("/v1/safe/coupons/redeem", {"code": "WELCOME", "user_id": 2}, {}, 409)],
    "S04": [("/v1/safe/auctions/bid", {"auction_id": 1, "user_id": 1, "amount": 5}, {}, 200), ("/v1/safe/auctions/bid", {"auction_id": 1, "user_id": 2, "amount": 3}, {}, 409)],
    "S05": [("/v1/safe/payments/charge", {"wallet_id": 1, "amount": 60}, KEY, 200), ("/v1/safe/payments/charge", {"wallet_id": 1, "amount": 60}, KEY, 409), ("/v1/safe/payments/charge", {"wallet_id": 1, "amount": 60}, OTHER_KEY, 409)],
    "S06": [("/v1/safe/cache/counter", {"key": "views"}, {}, 200)] * 2,
}
