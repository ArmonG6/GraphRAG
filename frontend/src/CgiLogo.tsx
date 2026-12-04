import logo from "./brand/CGI_logo_color_rgb.svg";

/**
 * CGI's logo: the official file from CGI's logo pack, shown as it is.
 *
 * CGI's rules: never redraw, recolour, stretch or restyle it, never place it over an image, keep
 * clear space of half its height on every side, and never show it under 50 px wide on screen.
 * The file's own margin is exactly that clear space, so nothing may sit inside the image's box;
 * styles.css (.logo) sizes the box as a whole, keeping its proportions.
 */
export default function CgiLogo() {
  return <img className="logo" src={logo} alt="CGI" width={84} height={53} />;
}
