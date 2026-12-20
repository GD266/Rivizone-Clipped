---
name: ui-design-polish
description: Pre-publish UI/UX polish rules to prevent websites from looking "vibe-coded" or AI-generated. Apply these checks when building, styling, or reviewing any web interface.
---

# UI Design Polish Skill

Always follow these 17 rules before finalizing or shipping any web UI so the finished site looks intentional, accessible, and production-ready rather than "vibe-coded."

---

## 1. Layout & Spacing

### Fewer Alignment Lines
* Align elements onto as few shared vertical and horizontal axes as possible. Eliminate stray edges where buttons, icons, headings, or text blocks sit slightly off-grid [00:00:00].

### Highlights Stick Out Past the Text
* Give active states, hover backgrounds, and selected nav rows horizontal padding that extends *past* the text column (`negative margin` + matching `padding`), keeping the text itself aligned with neighboring rows so the active row doesn't jump sideways [00:00:18].

### Nothing Scrolls Sideways
* Prevent horizontal overflow on every viewport, especially mobile. Wrap long URLs, code snippets, or strings with `overflow-wrap: anywhere` / `word-break: break-word` and constrain wide containers so the page never wiggles horizontally [00:00:22].

### Full Screens in `svh`
* Use `100svh` (small viewport height) instead of `100vh` or `100dvh` for full-height hero/screen sections so mobile pages don't jump when the browser address bar shows or hides [00:00:27].

---

## 2. Color, Gradients & Shadows

### Keep All Shades the Same Hue
* Don't mix warm grays, cool grays, and pure neutral grays. Derive your neutral palette from a single hue/tint family [00:00:09].

### Use My Design System
* Respect the project's existing design tokens and visual language. When a state needs semantic meaning (success, error, warning), keep the meaning clear while adapting the shade to fit the brand's palette instead of dropping in harsh default reds or greens [00:00:19].

### Use Eased Gradients, Not Linear Ones
* Linear fades create a hard, visible line where the color stops. Add intermediate eased color stops so gradients dissolve smoothly into the background [00:00:11].

### Tint Shadows on Colored Backgrounds
* Plain gray/black shadows look muddy on saturated surfaces. Tint `box-shadow` colors using a darker shade of the surface's own hue [00:00:30].

---

## 3. Typography

### Never Let Button Text Wrap
* Keep button labels short and concise, and apply `white-space: nowrap` so buttons never break onto two lines on narrow mobile screens [00:00:10].

### Use Slashed Zeros in Code & Codes
* Apply `font-variant-numeric: slashed-zero` (and a font that supports it) for access codes, IDs, verification tokens, and inline code so users never confuse `0` (zero) with `O` (letter O) [00:00:13].

### No Thin Fonts on Small Text
* Avoid thin/light font weights (`100`–`300`) at small sizes where strokes vanish. Use Regular (`400`) or Medium (`500`) for body text, captions, and UI labels [00:00:24].

### Hang Quote Marks Outside the Text
* Align the first letter of a quoted line with the rest of the left edge by hanging opening quotation marks outside the text box (`hanging-punctuation: first` or negative `text-indent`) [00:00:32].

---

## 4. Motion & Compositing

### Never Let Animations Drop Below 24 fps
* Target smooth 60 fps motion (and never below 24 fps). Animate GPU-friendly properties (`transform`, `opacity`) instead of layout-thrashing properties (`top`, `left`, `width`, `height`) [00:00:05].

### Fade Overlapping Elements as One Group
* When fading stacked or overlapping elements (like overlapping avatar stacks or layered cards), wrap them in a parent container and apply `opacity` to the group (or use `isolation: isolate` as needed). Fading children individually makes their overlap seams show through [00:00:15].

---

## 5. Accessibility

### Never Remove the Focus Ring
* Do not apply `outline: none` without providing a visible replacement. Use `:focus-visible` with a clear, high-contrast ring so keyboard users never lose their place [00:00:21].

### Show Urgency in Words, Not Just Red
* Never rely on color alone to communicate errors, overdue states, or urgency. Pair color cues with explicit words and/or icons (e.g., `⚠ Past due` + `Pay now`) so color-blind users get the full message [00:00:25].

---

## 6. Shipping & Metadata

### Add Meta Tags & a Preview Image
* Before publishing, replace default framework titles/descriptions (like `"Create Next App"`) with real `<title>`, `<meta name="description">`, Open Graph (`og:title`, `og:description`, `og:image`), and Twitter card tags so links look polished in Google search results and group chats [00:00:04].

---

## Pre-Publish Checklist
- [ ] Shared alignment axes (no stray edges)
- [ ] Proper `<title>`, meta description, and preview image (`og:image`)
- [ ] Smooth animations (>= 24 fps, targeting 60 fps)
- [ ] Single-hue neutral/gray palette
- [ ] Buttons stay on one line (`white-space: nowrap`)
- [ ] Eased multi-stop gradients
- [ ] Slashed zeros (`font-variant-numeric: slashed-zero`) on codes/IDs
- [ ] Overlapping elements fade as a single group
- [ ] Active highlights stick out past the text edge
- [ ] Follows the project's design system tokens
- [ ] Visible `:focus-visible` rings preserved
- [ ] Zero horizontal overflow on mobile
- [ ] Regular/Medium weight (no thin strokes) on small text
- [ ] Urgency/status communicated with words/icons, not just color
- [ ] Full-height sections use `100svh`
- [ ] Tinted shadows on colored backgrounds
- [ ] Hanging quotation marks aligned outside the text edge