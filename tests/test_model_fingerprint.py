"""Offline regression tests. Numeric fixtures are from Dubias c45b73c, holdout/samples.jsonl.

MIT, Copyright (c) 2026 xqy2006. See agent_switch/fingerprint_data/LICENSE.txt.
GPT-5.5 group-1 ordered by length and Claude Sonnet 4.6 group-2 probe-1,
whitespace normalized. None of these answers are part of the centroid bank.
"""

import random
import unittest

from agent_switch import model_fingerprint as fp


GPT = [
    """247 18 331 92 154 306 41 219 277 63 128 350 7 191 265 104 323 56 238 14 299 171 82 344 203 117 29
    253 136 315 68 225 12 289 158 337 74 196 266 45 302 109 352 87 231 3 178 319 145 58 274 132 24 341
    211 97 256 36 187 328 69 243 151 11 294 121 355 80 205 167 31 312 239 101 49 283 140 333 22 176 260
    89 348 115 6 221 307 54 194 72 252 130 339 16 281 108 217 65 149 321 38 233 95 346 184 27 271 124
    310 52 199 76 332 142 9 287 163 234 112 302 47 259 173 349 84 216 33 292 126 201 66 335 155 23 268
    99 314 181 57 244 353 138 4 227 90 296 166 37 319 118 255 70 342 205 13 278 147 229 61 306 100 186
    32 350 264 120 75 291 158 241 20 326 135 213 46 300 88 175 337 113 251 60 288 144 8 232 197 316 106
    39 354 169 270 81 218 26 303 131 55 246 93 340 157 2 280 190 42 324 111 235 64 297 150 209 17 345
    122 261 73 179 308 51 226 134 330 96 19 284 172 249 67 317 146 5 273 202 85 351 119 228 34 290 160
    248 79 325 105 10 267 188 44 309 137 222 71 347 153 30 295 116 206 59 334 168 1 242 94 311 127 276
    40 198 329 83 253 21 174 301 129 236 62 343 152 280 107 25 214 318 98 185 351 141 48 272 195 15 338
    123 257 77 304 162 224""",
    """274 19 338 121 6 203 287 52 349 164 91 236 47 311 128 255 14 184 329 73 218 3 142 301 97 346 58 190
    267 25 117 354 209 66 279 134 322 8 176 243 101 299 35 153 340 224 81 260 12 196 305 69 231 148 355
    44 109 271 163 320 87 28 252 137 331 205 59 294 113 1 186 347 40 266 124 318 75 229 16 172 342 94
    291 157 213 54 326 105 238 31 145 350 199 83 276 10 182 307 63 247 118 335 22 169 288 132 49 221 353
    90 159 264 37 309 194 71 251 126 15 344 208 57 280 102 333 242 4 178 315 85 226 139 30 348 115 269
    67 201 324 150 92 234 18 296 175 337 43 258 110 284 7 216 161 303 79 235 51 189 314 133 277 24 352
    141 62 212 326 99 248 11 185 339 72 292 155 33 223 108 270 345 65 198 306 123 2 240 173 319 88 261
    46 151 332 20 204 295 78 230 136 351 56 167 312 104 289 39 219 144 325 93 254 13 180 300 68 237 116
    341 27 202 154 278 5 225 98 317 187 60 246 131 334 76 215 29 160 304 112 272 45 195 343 84 249 17
    147 298 70 206 321 119 256 38 181 310 53 239 129 327 9 168 283 100 232 74 214 350 125 302 34 191 265
    80 336 156 23 228 107 275 42 308 170 59 253 135 316 89 211 48 290 122 347 64 197 281 21 233 149 330
    96 259 36 174 313 82 244 111 286 26 220 158 349 55""",
    """247 18 331 106 289 54 173 342 7 225 94 310 138 66 352 121 203 31 276 149 4 317 88 241 166 333 59 214
    127 348 72 260 11 196 304 44 319 99 232 145 350 82 271 23 187 336 115 251 69 298 13 221 157 309 40
    181 346 96 255 2 132 293 76 207 339 51 168 283 120 315 35 229 109 354 199 62 267 142 325 16 238 85
    301 154 47 211 330 124 275 9 185 343 90 257 133 305 70 218 161 27 349 117 244 56 291 174 322 101 234
    5 146 312 81 266 193 38 337 139 223 68 288 19 355 163 113 300 52 205 328 104 236 171 14 284 73 351
    128 216 42 314 189 93 261 20 340 152 227 63 295 111 8 249 177 321 58 302 135 268 33 198 345 78 220
    156 11 307 91 240 169 326 45 278 118 253 6 209 334 86 192 265 141 347 102 231 64 294 148 3 320 175
    243 55 311 126 201 36 353 84 272 159 24 338 107 226 67 290 183 15 254 131 306 49 217 350 97 239 164
    30 281 112 344 77 204 150 321 12 269 186 57 297 123 332 92 215 41 258 170 303 134 22 341 197 74 230
    158 287 105 32 316 191 60 245 279 147 10 324 80 206 352 119 262 37 308 172 233 95 286 53 219 136 318
    25 195 349 110 248 71 301 162 335 182 274 100 29 224 151 1 310 87 263 129 346 62 208 143 327 48 242
    116 285 17 202 353 79 270 137 314 165 305 34 256 98 329 180 21 237 155 292 65 212 348 122""",
]
CLAUDE = """47 312 83 251 174 39 298 127 355 64 219 341 18 276 93 187 44 309 152 71 234 118 283 56 341 199 27
    314 88 243 167 52 301 136 74 228 349 13 291 105 263 47 318 82 215 159 33 287 121 354 68 247 193 41
    306 143 77 232 355 19 298 114 267 53 341 188 35 309 124 276 62 218 347 91 253 17 334 107 271 58 199
    43 312 156 84 237 113 289 55 342 178 26 305 139 73 248 192 37 316 101 263 48 333 117 281 65 214 352
    97 243 29 308 154 78 237 112 290 54 343 187 31 304 142 76 231 349 16 297 133 69 252 47 318 102 275
    61 219 354 93 248 34 311 147 83 226 110 293 57 342 186 30 307 145 79 234 118 284 52 339 173 25 298
    136 72 227 351 95 243 18 305 141 77 232 116 289 53 338 182 28 309 147 83 238 122 287 51 344 178 24
    311 149 75 228 112 278 48 335 169 33 314 98 267 53 336 184 27 308 144 79 233 117 293 57 342 176 22
    303 139 75 230 114 280 46 337 173 17 306 142 78 233 119 285 49 340 176 32 311 147 83 238 122 278 44
    329 165 21 308 144 80 235 119 295 59 344 178 34 313 149 85 240 124 290 54 339 175 19 302 138 74 229
    113 289 53 342 178 24 307 143 79 234 118 284 48 337 173 29 312 148 84 239 123 289 55 340 176 22 305"""


class ModelFingerprintTests(unittest.TestCase):
    def test_challenges_and_bank(self):
        prompts = fp.challenges()
        self.assertEqual(len(set(prompts)), 3)
        for text, count in zip(prompts, (294, 311, 329)):
            self.assertIn(str(count), text)
            self.assertIn("355", text)
        prompts.clear()
        self.assertEqual(len(fp.challenges()), 3)
        bank = fp._bank()
        self.assertEqual(len(bank["models"]), 84)
        self.assertEqual(set(bank["samples"]), set(bank["models"]))
        self.assertIn("c45b73c", bank["source"])
        self.assertEqual(bank["license"], "MIT")

    def test_ranking_independent_of_claim(self):
        result = fp.analyze(GPT, "openai/gpt-5.5-2026-04-23-xhigh")
        self.assertEqual(result["valid"], 3)
        self.assertEqual(result["status"], "match")
        self.assertEqual(result["candidates"][0]["model"], "gpt-5.5")
        scores = [x["score"] for x in result["candidates"]]
        self.assertTrue(all(0 <= score <= 1 for score in scores))
        self.assertEqual(scores, sorted(scores, reverse=True))
        for claim, expected in (("gpt-5.4", "different"), ("other-model", "inconclusive")):
            with self.subTest(claim=claim):
                result2 = fp.analyze(GPT, claim)
                self.assertEqual(result2["status"], expected)
                self.assertEqual(result2["candidates"], result["candidates"])

    def test_reject_bad_incomplete_and_duplicated_answers(self):
        for replies in ([], GPT[:2], GPT + [GPT[0]], [GPT[0], GPT[0], GPT[2]],
                        [None, *GPT[1:]], ["1, 2, 3", *GPT[1:]], ["-1 " + GPT[0], *GPT[1:]],
                        ["prefix " + GPT[0], *GPT[1:]], [GPT[0][:600], *GPT[1:]],
                        ["999 " * 294, *GPT[1:]], ["1, 2, 3, 4, 5 " * 60, *GPT[1:]],
                        [" ".join(map(str, range(1, 295))), *GPT[1:]]):
            with self.subTest(length=len(replies)):
                result = fp.analyze(replies, "gpt-5.5")
                self.assertEqual(result["status"], "inconclusive")
                self.assertEqual(result["candidates"], [])

    def test_conflicting_and_unrelated_replies(self):
        rng = random.Random(12345)
        noise = [" ".join(str(rng.randint(1, 355)) for _ in range(n)) for n in (294, 311, 329)]
        for replies in ([CLAUDE, *GPT[1:]], noise):
            result = fp.analyze(replies, "gpt-5.5")
            self.assertEqual(result["valid"], 3)
            self.assertEqual(result["status"], "inconclusive")

    def test_route_aliases(self):
        self.assertEqual(fp._identity("anthropic/claude-opus-4-8-20260901"), "claude-opus-4.8")
        self.assertEqual(fp._identity("deepseek-v4.1-flash-1214"), "deepseek-v4.1-flash-1214")
        self.assertEqual(fp._identity("gpt-5.5-mini"), "gpt-5.5-mini")
