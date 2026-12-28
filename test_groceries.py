import unittest
from unittest.mock import patch

import app


class GroceryTests(unittest.TestCase):
    def test_recipe_search_terms(self):
        for line, expected in [
            ("red bell peppers (about 1 pound) seeded and quartered", "red bell peppers"),
            ('yellow onions, cut into wedges about 3/4 " wide', "yellow onions"),
            ("2 large carrots, cut into chunks", "carrots"),
            ("yellow onions, 1", "yellow onions"),
            ("1 can of diced tomatoes", "diced tomatoes"),
            ("organic sliced bread", "organic sliced bread"),
            ("dried apricots", "dried apricots"),
        ]:
            with self.subTest(line=line):
                self.assertEqual(app.search_term_for(line), expected)

    @patch("app.token_for_session", return_value={"access_token": "test"})
    @patch("app.requests.put")
    def test_cart_quantities(self, put, token):
        client = app.app.test_client()
        for invalid in ["0", "-1", "1.5", "100"]:
            response = client.post("/add-to-cart", data={
                "selected_upc": "123", "selected_quantity": invalid,
            })
            self.assertEqual(response.status_code, 400)
        put.assert_not_called()
        client.post("/add-to-cart", data={
            "selected_upc": ["123", "456", "123"],
            "selected_quantity": ["2", "1", "3"],
        })
        self.assertEqual(put.call_args.kwargs["json"]["items"], [
            {"upc": "123", "quantity": 5, "modality": "PICKUP"},
            {"upc": "456", "quantity": 1, "modality": "PICKUP"},
        ])
