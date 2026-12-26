# Google AI Pro trials and subscriptions

The dashboard has **Settings**, **Ultra** and **Pro** tabs.

1. Prepare an authorized Android device or MuMu instance using the existing environment guide. Keep Google One open on the intended Play profile.
2. Connect the device and select it using the existing dashboard controls.
3. To inspect the 19 Pro product IDs read-only in batches, run the diagnostic `pro_trials.py` CLI (**Live Status** / console output shows observed zero-price introductory periods shortest-to-longest with subsequent billing phases).
4. In **Pro**, select **Run this step** beside **Pro + YouTube + Home**. The toolkit compares a possible 18-month Pro trial with monthly prices for YouTube Premium Individual and Google Home. The Home tier and combined availability are unverified. **Stop scan** cancels this price query.
5. If Google Play returns no Home product, the review shows **Pro + YouTube** only. Check the listed items and prices. **Continue** authorizes the toolkit to recheck the selected account, device and prices, then request one checkout. Listed add-ons may cost money today. Google Play determines eligibility and may reject the combination. Verify each item, amount due and renewal date before manually confirming **Subscribe**. Cancel or press Esc to leave without checkout.
6. Verify the subscription in Google Play. An interrupted transaction has an unknown outcome until verified.

The standalone `pro_bundle_preview.py` diagnostic remains read-only. It cannot verify the Play profile or authorize checkout. The dashboard uses `pro_bundle_checkout.py` with the existing account-bound engine. Real-device compatibility and promotional eligibility remain unverified.

See [installation](INSTALLATION.md) and [safety and billing](SAFETY.md).
