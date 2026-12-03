from unittest import mock

import refunds


def test_create_refund_posts_the_charge() -> None:
    with mock.patch("refunds.requests.post") as post:
        post.return_value.json.return_value = {"id": "re_1"}

        assert refunds.create_refund("ch_1") == {"id": "re_1"}

    assert post.call_args.kwargs["json"] == {"charge": "ch_1"}
