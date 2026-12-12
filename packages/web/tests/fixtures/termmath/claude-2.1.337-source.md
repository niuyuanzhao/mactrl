Here is the formula probe corpus, with plain prose around every item so that each formula sits inside an ordinary sentence.

F01 inline sum: the quantity $a_1 + b_1$ is the first pair.

F02 and F03 paired underscores: the product $a_i b_i$ sits next to $x_i + y_i$ in one sentence.

F04 stars: the expression $a*b*c$ should keep its stars intact.

F05 fraction: the ratio $\frac{a}{b}$ is a plain fraction.

F06 paren inline: the square \(x^2\) uses paren delimiters.

F07 bracket display:

\[ \sum_{i=1}^n i \]

F08 dollar display:

$$E=mc^2$$

F09 aligned block:

\begin{aligned}
f(x) &= (x+1)^2 \\
&= x^2 + 2x + 1
\end{aligned}

F10 to F13 escapes: the set $\{1,2\}$, the dot $a \cdot b$, the norm $\|x\|$, and the break $a \\ b$ all carry backslashes.

F14 underscore emphasis bait: the hats $\bar{x}_i + \bar{y}_{i}$ and the stars $a_n^{*} + b_n^{*}$ might be read as emphasis.

F15 long inline: $\sum_{k=1}^{n} \binom{n}{k} x^k y^{n-k} = (x+y)^n - y^n \quad \text{for all } x, y \in \mathbb{R}, n \ge 1$ continues after the formula.

- F16 bullet one with $\alpha_i + \beta_i$ inside.
- F17 bullet two with $\sqrt{x^2+y^2}$ inside.

1. F18 numbered one with $p \to q$ inside.
2. F19 numbered two with $\lim_{x \to 0} \frac{\sin x}{x} = 1$ inside.

> F20 quoted: the identity $e^{i\pi} + 1 = 0$ holds in the quote.

| Name | Formula |
|------|---------|
| F21 area | $\pi r^2$ |
| F22 mean | $\bar{x}_n = \frac{1}{n}\sum_{i=1}^{n} x_i$ |

- F25 bullet wrap: the binomial expansion $\sum_{k=0}^{n} \binom{n}{k} a^{k} b^{n-k} = (a+b)^{n}$ sits inside a long bullet line.

1. F26 numbered wrap: the Gaussian integral $\int_{-\infty}^{\infty} e^{-x^{2}} dx = \sqrt{\pi}$ sits inside a long numbered line.

> F27 quote wrap: the Cauchy-Schwarz bound $\left( \sum_{i=1}^{n} a_i b_i \right)^2 \le \sum_{i=1}^{n} a_i^2 \sum_{i=1}^{n} b_i^2$ holds inside a long quoted line.

| Name | Long formula |
|------|--------------|
| F28 wrap | $\sum_{k=0}^{n} \binom{n}{k} a^{k} b^{n-k} = (a+b)^{n} \quad \text{and} \quad \prod_{j=1}^{m} (1 + x^{j}) \ge 1 + \sum_{j=1}^{m} x^{j}$ |

F29 unbroken token: $\mathbf{x}^{\top}\mathbf{A}\mathbf{x}+\mathbf{b}^{\top}\mathbf{x}+c+\mathbf{x}^{\top}\mathbf{B}\mathbf{x}+d$ has no spaces.

F23 inline code: the span `$x$` is literal code.

F24 fenced code:

```latex
\begin{equation}
  \int_0^1 x\,dx = \frac{1}{2}
\end{equation}
```

That is the end of the corpus.