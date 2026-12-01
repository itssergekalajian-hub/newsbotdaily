import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import re
import tempfile
import unittest
from unittest import mock
import zoneinfo

os.environ.setdefault("TARGET_CHAT_ID", "test-chat")
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("GEMINI_API_KEY", "test-key")
zoneinfo.ZoneInfo = lambda _name: dt.timezone.utc

import daily_news
import insta_slides
import video
from PIL import Image


class InstagramUpgradeTests(unittest.TestCase):
    def test_slide_prompt_requires_grounded_emotional_complete_stories(self):
        self.assertNotIn("neutral", insta_slides.SLIDES_PROMPT.lower())
        self.assertIn("130-165 characters", insta_slides.SLIDES_PROMPT)
        self.assertIn("8-15 words", insta_slides.SLIDES_PROMPT)
        self.assertIn("never add, infer, or embellish",
                      insta_slides.SLIDES_PROMPT.lower())
        self.assertIn("dramatic Earth horizon", insta_slides.SLIDES_PROMPT)

    def test_validate_deck_and_fit_caption_keep_all_twenty_sentences(self):
        caption = (
            "Rescuers brought the missing children home after finding them "
            "safe before sunrise. Their family can finally reunite after a "
            "terrifying night, giving neighbors hope.")
        self.assertEqual(len(caption), 164)
        slides = [{
            "region": "World",
            "headline": (
                "DOCTORS CURE A BABY GIVEN **WEEKS TO LIVE** FROM A BRAIN TUMOR."),
            "caption": caption,
            "scene_prompt": "A rescue team welcomes a family home.",
            "badge": "GOOD NEWS",
            "photo": None,
            "source_post": 1,
            "source_url": "",
        } for _ in range(insta_slides.MAX_STORIES)]
        deck = insta_slides._validate_generated_deck(
            {"slides": slides, "comment_question": "Which story moved you?",
             "cover_scene_prompt": "Expressive people beneath Earth's horizon."},
            [], dt.date(2026, 12, 1), wire="")
        self.assertTrue(deck["slides"][0]["headline"].endswith("TUMOR"))
        result = insta_slides._fit_caption(
            deck["caption"], comment_question=deck["comment_question"],
            day=dt.date(2026, 12, 1))
        self.assertLessEqual(len(result), 2180)
        self.assertEqual(result.count("Rescuers brought"), 10)
        self.assertEqual(result.count(caption), 10)
        self.assertEqual(
            len(re.findall(
                r"Rescuers brought[^.]+\.\s+Their family[^.]+\.", result)),
            10,
        )
        self.assertIn("Which story moved you?", result)

    def test_story_headline_and_badge_render_without_punctuation_gaps(self):
        words = insta_slides._headline_words("**VITAL SUPPORT SHIPS**.")
        self.assertEqual(
            words,
            [("VITAL", True), ("SUPPORT", True), ("SHIPS", True)],
        )
        self.assertEqual(insta_slides._headline_words("SHIPS .")[0][0], "SHIPS")
        self.assertEqual(
            insta_slides._headline_words("**VITAL SUPPORT SHIPS.**"),
            words,
        )
        with tempfile.TemporaryDirectory() as work:
            background = os.path.join(work, "background.png")
            output = os.path.join(work, "slide.jpg")
            Image.new("RGB", (insta_slides.W, insta_slides.H), "#243040").save(
                background)
            insta_slides.render_story(
                work, 1, 12,
                {"headline": "**VITAL SUPPORT SHIPS**.",
                 "badge": "BREAKING NEWS"},
                "1 December 2026", background, output)
            self.assertTrue(os.path.isfile(output))
            self.assertGreater(os.path.getsize(output), 0)

    def test_emotion_feed_only_keeps_items_within_36_hours(self):
        now = dt.datetime.now(dt.timezone.utc)
        recent = (now - dt.timedelta(hours=4)).isoformat()
        stale = (now - dt.timedelta(hours=40)).isoformat()
        xml = f"""<rss><channel>
          <item><title>Recent rescue</title><link>https://news.test/new</link>
            <pubDate>{recent}</pubDate></item>
          <item><title>Old rescue</title><link>https://news.test/old</link>
            <updated>{stale}</updated></item>
          <item><title>Undated item</title><link>https://news.test/undated</link>
          </item>
        </channel></rss>"""
        response = mock.Mock(content=xml.encode())
        response.raise_for_status.return_value = None
        with mock.patch.object(insta_slides.requests, "get",
                               return_value=response):
            entries = insta_slides._fetch_emotion_feed(
                "https://feed.test/rss")

        self.assertEqual([entry["title"] for entry in entries],
                         ["Recent rescue", "Undated item"])
        self.assertIn("https://www.upi.com/rss/Odd_News/",
                      insta_slides.IG_EMOTION_FEEDS)
        self.assertIn(
            "http://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
            insta_slides.IG_EMOTION_FEEDS)

    def test_caption_boilerplate_varies_by_day_without_other_handles(self):
        rendered = [
            insta_slides._fit_caption("A story.", day=dt.date(2026, 11, 28)
                                      + dt.timedelta(days=offset))
            for offset in range(4)
        ]
        headers = [caption.split("\n\n", 1)[0] for caption in rendered]
        self.assertEqual(len(set(headers)), 4)
        for caption in rendered:
            self.assertIn("@midworlddaily", caption)
            self.assertIn("link in bio", caption.lower())
            self.assertNotIn("@midworldnews", caption.lower())

    def test_transient_ingestion_codes_exclude_throttles_and_403(self):
        self.assertTrue(insta_slides._is_transient_ingestion_error(
            RuntimeError('{"error":{"code":2207032}}')))
        for error in (
                '{"error":{"code":4,"error_subcode":2207051},'
                '"status_code":"ERROR"}',
                '{"error":{"code":2207042},"status_code":"ERROR"}',
                '{"error":{"code":2207050},"status_code":"ERROR"}'):
            self.assertFalse(insta_slides._is_transient_ingestion_error(
                RuntimeError(error), allow_container_error_status=True))
        forbidden = insta_slides.requests.Response()
        forbidden.status_code = 403
        error = insta_slides.requests.HTTPError("403", response=forbidden)
        self.assertFalse(insta_slides._is_transient_ingestion_error(
            error, allow_container_error_status=True))
        self.assertTrue(insta_slides._is_transient_ingestion_error(
            RuntimeError('{"status_code":"ERROR"}'),
            allow_container_error_status=True))
        self.assertFalse(insta_slides._is_transient_ingestion_error(
            RuntimeError('{"status_code":"ERROR"}')))

    def test_verify_recently_published_carousel_by_caption(self):
        response = insta_slides.requests.Response()
        response.status_code = 200
        matching_caption = (
            "A story from the right caption prefix and enough words to make "
            "this comfortably longer than sixty characters.")
        response._content = json.dumps({"data": [{
            "id": "carousel-live",
            "media_type": "CAROUSEL_ALBUM",
            "caption": matching_caption,
            "timestamp": "2020-01-01T00:00:00+00:00",
        }]}).encode()
        with (
            mock.patch.object(insta_slides.requests, "get",
                              return_value=response) as get,
            mock.patch.object(insta_slides.time, "sleep") as sleep,
        ):
            result = insta_slides._verify_published_recently(
                "user", "token", "https://graph.test/v21.0",
                matching_caption + "\n\nFooter")

        self.assertEqual(result, "carousel-live")
        sleep.assert_called_once_with(15)
        self.assertEqual(get.call_args.kwargs["params"]["limit"], 5)

    def test_recent_headline_file_prunes_old_and_caps_to_40(self):
        day = dt.date(2026, 11, 28)
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "slides", "recent_headlines.json")
            os.makedirs(os.path.dirname(path))
            records = [
                {"date": "2026-11-24", "headline": "Too old"},
                {"date": "2026-11-26", "headline": "Three days old"},
            ]
            records.extend(
                {"date": "2026-11-27", "headline": f"Headline {index:02d}"}
                for index in range(45)
            )
            with open(path, "w", encoding="utf-8") as file:
                json.dump(records, file)
            with mock.patch.object(insta_slides, "RECENT_HEADLINES_PATH", path):
                self.assertEqual(len(insta_slides._load_recent_headlines(day)), 40)
                self.assertEqual(
                    insta_slides._load_recent_headlines(day)[-1],
                    "Headline 44",
                )
                insta_slides._record_recent_headlines(
                    {"slides": [{"headline": "A **NEW STORY**"}]}, day)
                updated = insta_slides._recent_headline_records(day)

        self.assertEqual(len(updated), 40)
        self.assertEqual(updated[-1]["headline"], "A NEW STORY")
        self.assertTrue(all(record["date"] != "2026-11-24"
                            for record in updated))

    def test_write_deck_includes_recent_headlines_in_editorial_prompt(self):
        response = mock.Mock(
            ok=True,
            status_code=200,
            json=mock.Mock(return_value={
                "candidates": [{
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": "{}"}]},
                }],
            }),
        )
        with (
            mock.patch.object(insta_slides, "_text_model_attempts",
                              return_value=("mock-model",)),
            mock.patch.object(insta_slides.dn, "_photo_parts", return_value=[]),
            mock.patch.object(insta_slides.dn, "_extract_json", return_value={}),
            mock.patch.object(insta_slides, "_validate_generated_deck",
                              return_value={"ok": True}),
            mock.patch.object(insta_slides.requests, "post",
                              return_value=response) as post,
        ):
            result = insta_slides.write_deck(
                [], dt.date(2026, 11, 28), wire="", emotion_items=[],
                recent_headlines=["THE SAME EVENT FROM YESTERDAY"],
            )

        prompt = post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("THE SAME EVENT FROM YESTERDAY", prompt)
        self.assertIn("major new factual development", prompt)
        self.assertEqual(result, {"ok": True})

    def test_schedule_gate_matches_cron_to_beirut_dst_offset(self):
        workflow = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            ".github", "workflows", "instagram.yml")
        with open(workflow, encoding="utf-8") as file:
            contents = file.read()
        self.assertIn('[ "$OFFSET" = "+0200" ]', contents)
        self.assertIn('[ "$SCHEDULE" = "15 22 * * *" ]', contents)
        self.assertIn('[ "$OFFSET" = "+0300" ]', contents)
        self.assertIn('[ "$SCHEDULE" = "15 21 * * *" ]', contents)
        self.assertNotIn('$(date +%H)', contents)
        carousel_publish = contents.index("- name: Publish to Instagram")
        reel_render = contents.index("- name: Render optional Reel")
        reel_publish = contents.index("- name: Publish optional Reel")
        self.assertLess(carousel_publish, reel_render)
        self.assertLess(reel_render, reel_publish)

    def test_video_target_bitrate_matches_required_bounds(self):
        self.assertEqual(daily_news.target_video_bitrate(1), 2200)
        self.assertEqual(
            daily_news.target_video_bitrate(600),
            min(2200, max(100, int((40 * 8192) / 600) - 136)),
        )
        self.assertEqual(daily_news.target_video_bitrate(100000), 100)
        with mock.patch.object(video, "VIDEO_BITRATE_KBPS", None):
            video.set_video_bitrate(1234)
            args = video._encoding_args()
            self.assertIn("-b:v", args)
            self.assertIn("1234k", args)
            self.assertIn("1382k", args)
            self.assertIn("2468k", args)
            self.assertNotIn("-crf", args)
        video.VIDEO_BITRATE_KBPS = None

    def test_safety_reencode_uses_42_mib_budget_and_vbv_limits(self):
        with (
            mock.patch.object(video, "probe_duration", return_value=600),
            mock.patch.object(video, "run") as run,
        ):
            video.reencode_for_telegram("large.mp4", "safe.mp4", target_mib=42)

        command = run.call_args.args[0]
        self.assertIn("-preset", command)
        self.assertEqual(command[command.index("-preset") + 1], "ultrafast")
        self.assertEqual(command[command.index("-b:v") + 1], "395k")
        self.assertEqual(command[command.index("-maxrate") + 1], "442k")
        self.assertEqual(command[command.index("-bufsize") + 1], "790k")

    def test_carousel_container_error_recreates_children_and_publishes(self):
        with tempfile.TemporaryDirectory() as work:
            deck = {
                "date": "2026-11-28",
                "caption": ("Here's What Happened in the World in the Last "
                            "24 Hours:\n\nCaption."),
            }
            with open(os.path.join(work, "deck.json"), "w",
                      encoding="utf-8") as file:
                json.dump(deck, file)
            for index in range(1, insta_slides.MAX_SLIDES + 1):
                with open(os.path.join(work, f"{index:02d}.jpg"), "wb") as file:
                    file.write(b"image")

            carousel_count = 0
            child_count = 0

            def response(payload):
                result = insta_slides.requests.Response()
                result.status_code = 200
                result._content = json.dumps(payload).encode()
                return result

            def post(url, data, timeout):
                nonlocal carousel_count, child_count
                if url.endswith("/media_publish"):
                    return response({"id": "published"})
                if data.get("media_type") == "CAROUSEL":
                    carousel_count += 1
                    return response({"id": f"carousel-{carousel_count}"})
                child_count += 1
                return response({"id": f"child-{child_count}"})

            wait_results = (
                [RuntimeError(
                    '{"error":{"code":2207001},"status_code":"ERROR"}')]
                + [None] * insta_slides.MAX_SLIDES
                + [RuntimeError(
                    '{"status_code":"ERROR","error":{"code":2207032}}')]
                + [None] * (insta_slides.MAX_SLIDES + 1)
            )
            with (
                mock.patch.object(insta_slides, "OUT_DIR", work),
                mock.patch.object(insta_slides, "IG_MARKER",
                                  os.path.join(work, ".last_ig")),
                mock.patch.dict(os.environ, {
                    "IG_ACCESS_TOKEN": "test-token",
                    "IG_USER_ID": "123",
                    "GITHUB_REPOSITORY": "owner/repo",
                    "FORCE_SLIDES": "1",
                }),
                mock.patch.object(insta_slides.subprocess, "check_output",
                                  return_value="fresh-commit-sha\n"),
                mock.patch.object(insta_slides.requests, "post",
                                  side_effect=post) as post_mock,
                mock.patch.object(insta_slides, "_wait_for_container",
                                  side_effect=wait_results) as wait,
                mock.patch.object(insta_slides.time, "sleep") as sleep,
            ):
                insta_slides.publish()

            self.assertEqual(carousel_count, 2)
            self.assertEqual(child_count, insta_slides.MAX_SLIDES * 2 + 1)
            self.assertEqual(wait.call_count, insta_slides.MAX_SLIDES * 2 + 3)
            self.assertEqual(post_mock.call_args_list[-1].kwargs["data"]
                             ["creation_id"], "carousel-2")
            first_image_url = post_mock.call_args_list[0].kwargs["data"]["image_url"]
            retried_child_url = post_mock.call_args_list[1].kwargs[
                "data"]["image_url"]
            retried_image_url = post_mock.call_args_list[
                insta_slides.MAX_SLIDES + 2
            ].kwargs["data"]["image_url"]
            self.assertIn("fresh-commit-sha/", first_image_url)
            self.assertTrue(first_image_url.endswith("/01.jpg"))
            self.assertTrue(retried_child_url.endswith(
                "/01.jpg?attempt=2"))
            self.assertTrue(retried_image_url.endswith(
                "/01.jpg?attempt=2"))
            sleep_values = [call.args[0] for call in sleep.call_args_list]
            self.assertIn(6, sleep_values)
            self.assertIn(10, sleep_values)
            self.assertIn(4.0, sleep_values)
            self.assertEqual(sleep_values.count(2.5), 2 * (
                insta_slides.MAX_SLIDES - 1) + 2)

    def test_2207051_verifies_live_post_without_recreating_containers(self):
        with tempfile.TemporaryDirectory() as work:
            with open(os.path.join(work, "deck.json"), "w",
                      encoding="utf-8") as file:
                json.dump({
                    "date": "2026-11-28",
                    "caption": ("Here's What Happened in the World in the "
                                "Last 24 Hours:\n\nLive caption story."),
                }, file)
            for index in range(1, insta_slides.MAX_SLIDES + 1):
                with open(os.path.join(work, f"{index:02d}.jpg"), "wb") as file:
                    file.write(b"image")

            child_posts = 0
            carousel_posts = 0
            publish_posts = 0

            def response(payload, status=200):
                result = insta_slides.requests.Response()
                result.status_code = status
                result._content = json.dumps(payload).encode()
                return result

            def post(url, data, timeout):
                nonlocal child_posts, carousel_posts, publish_posts
                if url.endswith("/media_publish"):
                    publish_posts += 1
                    return response({
                        "error": {
                            "code": 4,
                            "error_subcode": 2207051,
                            "message": "request throttled",
                        },
                    }, status=400)
                if data.get("media_type") == "CAROUSEL":
                    carousel_posts += 1
                    return response({"id": "carousel-container"})
                child_posts += 1
                return response({"id": f"child-{child_posts}"})

            with (
                mock.patch.object(insta_slides, "OUT_DIR", work),
                mock.patch.object(insta_slides, "IG_MARKER",
                                  os.path.join(work, ".last_ig")),
                mock.patch.dict(os.environ, {
                    "IG_ACCESS_TOKEN": "test-token",
                    "IG_USER_ID": "123",
                    "GITHUB_REPOSITORY": "owner/repo",
                    "FORCE_SLIDES": "1",
                }),
                mock.patch.object(insta_slides.subprocess, "check_output",
                                  return_value="fresh-commit-sha\n"),
                mock.patch.object(insta_slides.requests, "post",
                                  side_effect=post),
                mock.patch.object(insta_slides, "_wait_for_container"),
                mock.patch.object(insta_slides,
                                  "_verify_published_recently",
                                  return_value="carousel-live") as verify,
                mock.patch.object(insta_slides,
                                  "_alert_instagram_publish_failure") as alert,
                mock.patch.object(insta_slides.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                insta_slides.publish()

            self.assertEqual(child_posts, insta_slides.MAX_SLIDES)
            self.assertEqual(carousel_posts, 1)
            self.assertEqual(publish_posts, 1)
            verify.assert_called_once()
            alert.assert_not_called()
            self.assertIn(
                "published to Instagram (verified after 2207051): "
                "media carousel-live",
                output.getvalue(),
            )
            with open(os.path.join(work, ".last_ig"),
                      encoding="utf-8") as file:
                self.assertEqual(file.read(), "2026-11-28")

    def test_large_telegram_video_is_safety_reencoded_before_send(self):
        with tempfile.TemporaryDirectory() as work:
            source = os.path.join(work, "brief.mp4")
            with open(source, "wb") as file:
                file.truncate(48 * 1024 * 1024)
            upload_sizes = []

            def reencode(_source, target, target_mib):
                self.assertEqual(target_mib, 42)
                with open(target, "wb") as file:
                    file.write(b"small safe video")

            def send(_method, _data, files):
                upload_sizes.append(os.path.getsize(files["video"].name))

            with (
                mock.patch.object(video, "reencode_for_telegram",
                                  side_effect=reencode) as reencode_mock,
                mock.patch.object(daily_news, "send", side_effect=send),
            ):
                daily_news.publish_video(dt.date(2026, 11, 28), "", source)

            reencode_mock.assert_called_once()
            self.assertEqual(upload_sizes, [len(b"small safe video")])

    def test_telegram_send_video_logs_http_status_and_full_response(self):
        response = insta_slides.requests.Response()
        response.status_code = 413
        response._content = b"full Telegram response body"
        stderr = io.StringIO()
        with (
            mock.patch.object(daily_news.requests, "post",
                              return_value=response),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(insta_slides.requests.HTTPError),
        ):
            daily_news.send("sendVideo", {"chat_id": "test-chat"})

        self.assertIn("HTTP 413", stderr.getvalue())
        self.assertIn("full Telegram response body", stderr.getvalue())

    def test_reel_renders_three_4k_motion_clips_and_static_outro(self):
        with tempfile.TemporaryDirectory() as work:
            scenes = os.path.join(work, "reel_scenes")
            os.makedirs(scenes)
            slides = [
                {"headline": f"STORY {index} **HEADLINE**",
                 "caption": "First factual sentence. Second factual sentence.",
                 "scene_prompt": f"Photorealistic scene {index}"}
                for index in range(1, 4)
            ]
            with open(os.path.join(work, "deck.json"), "w",
                      encoding="utf-8") as file:
                json.dump({"date": "2026-11-28", "slides": slides}, file)
            for index in range(1, 4):
                from PIL import Image
                Image.new("RGB", (1080, 1920), "navy").save(
                    os.path.join(scenes, f"{index:02d}.jpg"))

            commands = []

            def fake_run(command):
                commands.append(command)
                output_path = command[-1]
                with open(output_path, "wb") as file:
                    file.write(b"x" * 2048)

            async def fake_speak(_text, path):
                with open(path, "wb") as file:
                    file.write(b"audio")

            with (
                mock.patch.object(insta_slides, "OUT_DIR", work),
                mock.patch.object(daily_news, "_speak", side_effect=fake_speak),
                mock.patch.object(video, "probe_duration",
                                  side_effect=[30, 30, 30, 63.5]),
                mock.patch.object(video, "run", side_effect=fake_run),
            ):
                output = insta_slides.render_reel()

            self.assertTrue(os.path.isfile(output))
            self.assertLess(os.path.getsize(output), 25 * 1024 * 1024)
            story_commands = [
                command for command in commands
                if any("reel_story_" in argument for argument in command)
            ]
            self.assertEqual(len(story_commands), 3)
            for command in story_commands:
                graph = command[command.index("-vf") + 1]
                self.assertIn("scale=2160:3840", graph)
                self.assertIn("zoompan=", graph)
                self.assertIn("drawtext=", graph)
                self.assertIn("atempo", command[command.index("-af") + 1])

    def test_publish_reel_waits_and_publishes_to_feed(self):
        with tempfile.TemporaryDirectory() as work:
            with open(os.path.join(work, "deck.json"), "w",
                      encoding="utf-8") as file:
                json.dump({
                    "date": "2026-11-28",
                    "slides": [
                        {"caption": "Story caption."},
                        {"caption": "Another story."},
                        {"caption": "Third story."},
                    ],
                }, file)
            reel = os.path.join(work, "reel.mp4")
            with open(reel, "wb") as file:
                file.write(b"reel")

            def response(payload):
                result = __import__("requests").Response()
                result.status_code = 200
                result._content = json.dumps(payload).encode()
                return result

            with (
                mock.patch.object(insta_slides, "OUT_DIR", work),
                mock.patch.dict(os.environ, {
                    "IG_ACCESS_TOKEN": "test-token",
                    "IG_USER_ID": "123",
                    "GITHUB_REPOSITORY": "owner/repo",
                }),
                mock.patch.object(insta_slides.requests, "post",
                                  side_effect=[
                                      response({"id": "container-1"}),
                                      response({"id": "published-1"}),
                                  ]) as post,
                mock.patch.object(insta_slides, "_wait_for_container") as wait,
            ):
                insta_slides.publish_reel()

            data = post.call_args_list[0].kwargs["data"]
            self.assertEqual(data["media_type"], "REELS")
            self.assertTrue(data["video_url"].endswith("/reel.mp4"))
            self.assertEqual(data["share_to_feed"], "true")
            wait.assert_called_once_with(
                "container-1", "test-token", insta_slides.graph_base("test-token"),
                attempts=25, sleep_seconds=4)
            with open(os.path.join(work, ".last_ig_reel"),
                      encoding="utf-8") as file:
                self.assertEqual(file.read(), "2026-11-28")

    def test_reel_publish_failure_is_non_fatal(self):
        with tempfile.TemporaryDirectory() as work:
            with open(os.path.join(work, "deck.json"), "w",
                      encoding="utf-8") as file:
                json.dump({"date": "2026-11-28", "slides": []}, file)
            with open(os.path.join(work, "reel.mp4"), "wb") as file:
                file.write(b"reel")
            with (
                mock.patch.object(insta_slides, "OUT_DIR", work),
                mock.patch.dict(os.environ, {
                    "IG_ACCESS_TOKEN": "test-token",
                    "IG_USER_ID": "123",
                }),
                mock.patch.object(insta_slides.requests, "post",
                                  side_effect=RuntimeError("test failure")),
            ):
                insta_slides.publish_reel()

    def test_anchor_talk_trims_voice_lead_in_before_sync(self):
        with tempfile.TemporaryDirectory() as work:
            calls = []

            def fake_run(command):
                calls.append(command)

            with (
                mock.patch.object(video, "probe_duration", return_value=8.0),
                mock.patch.object(video, "trim_leading_silence",
                                  return_value=os.path.join(work, "trim.mp3")) as trim,
                mock.patch.object(video, "_speech_onset", side_effect=[0.8, 0.0]),
                mock.patch.object(video, "run", side_effect=fake_run),
                mock.patch.object(video, "VIDEO_BITRATE_KBPS", 900),
            ):
                video.render_anchor_talk(
                    work, "anchor.mp4", "voice.mp3", "MIDWORLD DAILY",
                    "28 November 2026", os.path.join(work, "talk.mp4"))

            trim.assert_called_once_with(
                "voice.mp3", os.path.join(work, "talk_leadtrim.mp3"))
            self.assertEqual(len(calls), 1)
            audio_graph = calls[0][calls[0].index("-filter_complex") + 1]
            self.assertIn("adelay=800", audio_graph)
            self.assertIn("900k", calls[0])


if __name__ == "__main__":
    unittest.main()
