from subgen.xray import assign, frontal


def test_assign_needs_score_and_margin():
    # Clear match, a near tie (guess), and a stranger.
    scores = [[0.62, 0.20, 0.10], [0.40, 0.38, 0.10], [0.20, 0.25, 0.30]]
    assert assign(scores) == [0, None, None]


def test_one_face_per_actor():
    scores = [[0.50, 0.10], [0.70, 0.10]]
    assert assign(scores) == [None, 0]


def test_side_view_is_not_frontal():
    face = [0, 0, 100, 120, 40, 50, 70, 50, 55, 70, 45, 90, 65, 90, 0.9]
    side = [0, 0, 100, 120, 60, 50, 70, 50, 70, 70, 65, 90, 72, 90, 0.9]
    assert frontal(face) and not frontal(side)
